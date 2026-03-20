"""Orchestrator: multi-pass ensemble review at different chunk granularities."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Callable

from rich.console import Console

from fb_review_agent.agent.loop import run_agent_loop
from fb_review_agent.calibration.calibrator import calibrate_findings
from fb_review_agent.config import Config
from fb_review_agent.memory.store import PatternStore, format_patterns_for_template
from fb_review_agent.reasoning.code_review import CodeReviewTemplate
from fb_review_agent.review.diff_parser import FileDiff, ParsedDiff, parse_diff
from fb_review_agent.review.finding import (
    Finding,
    ReviewResult,
    ReviewSummary,
)


@dataclass
class DiffContext:
    """Metadata about the diff source, passed to the agent for Phase 0."""

    source: str  # "git", "github_pr", "everest_sandbox", "everest_ev_cli"
    revision_range: str = ""
    pr_number: int | None = None
    pr_title: str = ""
    pr_base_branch: str = ""
    pr_head_branch: str = ""
    sandbox_id: int | None = None
    sandbox_root: str = ""

    def format_for_template(self) -> str:
        """Render context as markdown for injection into the prompt."""
        if self.source == "git":
            return (
                f"## Diff Source\n\n"
                f"- **Source:** Git diff\n"
                f"- **Revision range:** `{self.revision_range}`\n\n"
                f"Use `git_log {self.revision_range}` to read commit messages for Phase 0."
            )
        elif self.source == "github_pr":
            lines = [
                f"## Diff Source\n\n",
                f"- **Source:** GitHub PR #{self.pr_number}\n",
                f"- **Title:** {self.pr_title}\n" if self.pr_title else "",
                f"- **Branches:** `{self.pr_base_branch}` \u2190 `{self.pr_head_branch}`\n",
                f"\nUse `git_log {self.pr_head_branch}` or `git_log {self.pr_base_branch}..{self.pr_head_branch}` to read commit messages for Phase 0.",
            ]
            return "".join(lines)
        elif self.source == "everest_sandbox":
            return (
                f"## Diff Source\n\n"
                f"- **Source:** Everest sandbox #{self.sandbox_id}\n\n"
                f"This is an Everest sandbox diff \u2014 there is no git history for this change. "
                f"For Phase 0, infer intent from the shape of the change (files touched, "
                f"symbols added/removed, naming patterns) rather than commit messages."
            )
        elif self.source == "everest_ev_cli":
            return (
                f"## Diff Source\n\n"
                f"- **Source:** Local Everest sandbox (ev-cli)\n"
                f"- **Sandbox root:** `{self.sandbox_root}`\n\n"
                f"This is a local Everest sandbox diff. For Phase 0, infer intent from "
                f"the shape of the change rather than commit messages. You can use "
                f"`list_files` and `read_file` to explore the sandbox."
            )
        return ""


console = Console(stderr=True)

# Three pass sizes: fine, medium, coarse — each with a distinct focus directive
PASS_CONFIGS = [
    {
        "name": "fine",
        "chunk_chars": 20_000,
        "label": "Deep line-level analysis",
        "focus": (
            "## Pass Focus: Line-Level Correctness\n\n"
            "This pass focuses on **fine-grained, line-level bugs**. Prioritize:\n"
            "- Off-by-one errors, fencepost problems\n"
            "- Null/undefined/None handling gaps\n"
            "- Type coercion surprises (falsy values, implicit casts)\n"
            "- Missing error handling on individual operations\n"
            "- Incorrect operator precedence or boolean logic\n"
            "- Resource leaks (unclosed handles, missing cleanup)\n\n"
            "Do NOT spend time on architectural concerns or cross-file patterns in this pass."
        ),
    },
    {
        "name": "medium",
        "chunk_chars": 50_000,
        "label": "Cross-file pattern detection",
        "focus": (
            "## Pass Focus: Cross-File Patterns & API Contracts\n\n"
            "This pass focuses on **interactions between files and modules**. Prioritize:\n"
            "- API contract consistency (caller expectations vs callee behavior)\n"
            "- Error propagation across module boundaries\n"
            "- Inconsistent handling of the same data type across files\n"
            "- Missing validation at trust boundaries\n"
            "- Shared state mutations with incomplete synchronization\n\n"
            "Do NOT report line-level typos or stylistic issues in this pass."
        ),
    },
    {
        "name": "coarse",
        "chunk_chars": 200_000,
        "label": "Architectural overview",
        "focus": (
            "## Pass Focus: Architectural Concerns\n\n"
            "This pass focuses on **high-level design issues**. Prioritize:\n"
            "- Missing abstractions or premature abstractions\n"
            "- Inconsistent patterns across the codebase\n"
            "- Layering violations (wrong dependency direction)\n"
            "- Missing extensibility points that the change should have introduced\n"
            "- Systemic error handling strategy gaps\n\n"
            "Do NOT report individual line-level bugs in this pass."
        ),
    },
]


def _reconstruct_file_diff(f: FileDiff) -> str:
    """Reconstruct a unified diff string for a single FileDiff."""
    lines = []
    lines.append(f"diff --git a/{f.source_file} b/{f.target_file}")
    if f.is_new:
        lines.append("new file mode 100644")
        lines.append("--- /dev/null")
        lines.append(f"+++ b/{f.target_file}")
    elif f.is_deleted:
        lines.append("deleted file mode 100644")
        lines.append(f"--- a/{f.source_file}")
        lines.append("+++ /dev/null")
    elif f.is_rename:
        lines.append(f"rename from {f.source_file}")
        lines.append(f"rename to {f.target_file}")
        lines.append(f"--- a/{f.source_file}")
        lines.append(f"+++ b/{f.target_file}")
    else:
        lines.append(f"--- a/{f.source_file}")
        lines.append(f"+++ b/{f.target_file}")

    for hunk in f.hunks:
        lines.append(f"@@ -{hunk.source_start},{hunk.source_length} +{hunk.target_start},{hunk.target_length} @@")
        lines.append(hunk.content.rstrip("\n"))

    return "\n".join(lines) + "\n"


def _truncate_file_diff(f: FileDiff, max_chars: int) -> FileDiff:
    """Truncate a single file's hunks so its reconstructed diff fits under max_chars.

    Keeps as many complete hunks as possible, then truncates the last one if needed.
    """
    from fb_review_agent.review.diff_parser import DiffHunk

    # Header size (diff --git, ---, +++ lines)
    header_size = len(f"diff --git a/{f.source_file} b/{f.target_file}\n--- a/{f.source_file}\n+++ b/{f.target_file}\n")
    budget = max_chars - header_size - 200  # 200 char buffer for safety

    kept_hunks = []
    used = 0
    for hunk in f.hunks:
        hunk_header = f"@@ -{hunk.source_start},{hunk.source_length} +{hunk.target_start},{hunk.target_length} @@\n"
        hunk_size = len(hunk_header) + len(hunk.content)

        if used + hunk_size <= budget:
            kept_hunks.append(hunk)
            used += hunk_size
        else:
            # Truncate this hunk's content to fit remaining budget
            remaining = budget - used - len(hunk_header)
            if remaining > 200:
                truncated_content = hunk.content[:remaining] + "\n... [truncated — file too large for single review pass]\n"
                kept_hunks.append(DiffHunk(
                    source_start=hunk.source_start,
                    source_length=hunk.source_length,
                    target_start=hunk.target_start,
                    target_length=hunk.target_length,
                    content=truncated_content,
                ))
            break

    return FileDiff(
        source_file=f.source_file,
        target_file=f.target_file,
        is_new=f.is_new,
        is_deleted=f.is_deleted,
        is_rename=f.is_rename,
        hunks=kept_hunks,
        added_lines=f.added_lines,
        removed_lines=f.removed_lines,
    )


def _chunk_files(files: list[FileDiff], max_chars: int) -> list[list[FileDiff]]:
    """Split files into chunks where each chunk's reconstructed diff fits under max_chars."""
    chunks: list[list[FileDiff]] = []
    current_chunk: list[FileDiff] = []
    current_size = 0

    for f in files:
        file_diff_text = _reconstruct_file_diff(f)
        file_size = len(file_diff_text)

        if file_size > max_chars:
            if current_chunk:
                chunks.append(current_chunk)
                current_chunk = []
                current_size = 0
            # Truncate the oversized file to fit within max_chars
            truncated = _truncate_file_diff(f, max_chars)
            chunks.append([truncated])
            continue

        if current_size + file_size > max_chars and current_chunk:
            chunks.append(current_chunk)
            current_chunk = []
            current_size = 0

        current_chunk.append(f)
        current_size += file_size

    if current_chunk:
        chunks.append(current_chunk)

    return chunks


# --- Deduplication ---

def _findings_similar(a: Finding, b: Finding) -> bool:
    """Check if two findings are about the same issue (should be deduplicated)."""
    # Same file and overlapping line ranges → likely same issue
    if a.file == b.file:
        overlap = (
            a.line_start <= b.line_end and b.line_start <= a.line_end
        ) if a.line_start > 0 and b.line_start > 0 else False
        if overlap:
            title_sim = SequenceMatcher(None, a.title.lower(), b.title.lower()).ratio()
            if title_sim > 0.4:
                return True

    # Different files but very similar titles → likely same pattern finding
    title_sim = SequenceMatcher(None, a.title.lower(), b.title.lower()).ratio()
    desc_sim = SequenceMatcher(
        None,
        a.description[:200].lower(),
        b.description[:200].lower(),
    ).ratio()

    if title_sim > 0.7 and desc_sim > 0.5:
        return True

    return False


def _pick_best(a: Finding, b: Finding) -> Finding:
    """Pick the better of two duplicate findings."""
    severity_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    confidence_order = {"high": 0, "medium": 1, "low": 2}

    a_score = (
        severity_order.get(a.severity.value, 9),
        confidence_order.get(a.confidence.value, 9),
        -len(a.references),
        -len(a.description),
    )
    b_score = (
        severity_order.get(b.severity.value, 9),
        confidence_order.get(b.confidence.value, 9),
        -len(b.references),
        -len(b.description),
    )

    winner = a if a_score <= b_score else b
    loser = b if winner is a else a

    # Merge references from the loser into the winner (without mutating the original list)
    existing_snippets = {r.snippet.strip() for r in winner.references if r.snippet}
    extra_refs = []
    for ref in loser.references:
        if ref.snippet.strip() not in existing_snippets:
            extra_refs.append(ref)
            existing_snippets.add(ref.snippet.strip())
    if extra_refs:
        winner.references = list(winner.references) + extra_refs

    return winner


def _deduplicate_findings(findings: list[Finding]) -> list[Finding]:
    """Remove duplicate findings, keeping the best version of each."""
    if not findings:
        return []

    deduped: list[Finding] = []
    for f in findings:
        merged = False
        for i, existing in enumerate(deduped):
            if _findings_similar(f, existing):
                deduped[i] = _pick_best(existing, f)
                merged = True
                break
        if not merged:
            deduped.append(f)

    # Re-number
    for i, f in enumerate(deduped):
        f.id = f"F{i + 1}"

    return deduped


# --- Merge ---

def _merge_results(results: list[ReviewResult], pass_labels: list[str] | None = None) -> ReviewResult:
    """Merge multiple review results, deduplicating findings."""
    all_findings: list[Finding] = []
    all_reasoning: list[str] = []
    total_summary = ReviewSummary()

    for i, r in enumerate(results):
        label = pass_labels[i] if pass_labels and i < len(pass_labels) else f"Pass {i + 1}"
        all_findings.extend(r.findings)

        if r.reasoning_log:
            all_reasoning.append(f"--- {label} ---\n{r.reasoning_log}")

        s = r.summary
        total_summary.total_files_reviewed = max(total_summary.total_files_reviewed, s.total_files_reviewed)
        total_summary.premises_established += s.premises_established
        total_summary.traces_performed += s.traces_performed
        total_summary.claims_investigated += s.claims_investigated
        total_summary.claims_refuted += s.claims_refuted

    # Deduplicate across all passes
    deduped = _deduplicate_findings(all_findings)

    total_summary.total_findings = len(deduped)
    total_summary.critical = sum(1 for f in deduped if f.severity.value == "critical")
    total_summary.high = sum(1 for f in deduped if f.severity.value == "high")
    total_summary.medium = sum(1 for f in deduped if f.severity.value == "medium")
    total_summary.low = sum(1 for f in deduped if f.severity.value == "low")

    return ReviewResult(
        findings=deduped,
        summary=total_summary,
        reasoning_log="\n\n".join(all_reasoning),
        raw_response="",
    )


# --- Single-pass review ---

def _maybe_calibrate(result: ReviewResult, diff_text: str, config: Config, repo_root: str) -> ReviewResult:
    """Run auto-severity calibration if enabled and there are findings."""
    if not config.calibration_enabled or not result.findings:
        return result

    try:
        console.print("[dim]Running auto-severity calibration...[/dim]")
        cal_result = calibrate_findings(result.findings, diff_text, config, repo_root)
        if cal_result.adjustments:
            adj_count = len(cal_result.adjustments)
            console.print(f"[dim]Calibration adjusted {adj_count} finding(s)[/dim]")
            for adj in cal_result.adjustments:
                console.print(f"  [dim]{adj.get('finding_id')}: {adj.get('old_severity')} → {adj.get('new_severity')} ({adj.get('reason', '')})[/dim]")
            result.findings = cal_result.calibrated_findings
            # Recount severities
            result.summary.critical = sum(1 for f in result.findings if f.severity.value == "critical")
            result.summary.high = sum(1 for f in result.findings if f.severity.value == "high")
            result.summary.medium = sum(1 for f in result.findings if f.severity.value == "medium")
            result.summary.low = sum(1 for f in result.findings if f.severity.value == "low")
        else:
            console.print("[dim]Calibration: no adjustments needed[/dim]")
    except Exception as e:
        console.print(f"[dim]Calibration skipped: {e}[/dim]")

    return result


def _run_single_pass(
    files: list[FileDiff],
    diff_text: str,
    chunk_chars: int,
    pass_name: str,
    pass_label: str,
    template: CodeReviewTemplate,
    system_prompt: str,
    config: Config,
    repo_root: str,
    on_tool_call: Callable[[str, dict], None] | None = None,
    known_patterns: str = "",
    pass_focus: str = "",
    diff_context_text: str = "",
) -> ReviewResult:
    """Run a single review pass at a given chunk size."""
    chunks = _chunk_files(files, chunk_chars)

    if len(chunks) == 1:
        console.print(f"  [dim]1 chunk (full diff)[/dim]")
        return _review_chunk(
            chunks[0], diff_text, template, system_prompt, config, repo_root,
            on_tool_call, known_patterns=known_patterns, pass_context=pass_focus,
            diff_context=diff_context_text,
        )

    use_parallel = config.parallel_chunks and len(chunks) > 1

    if use_parallel:
        return _run_chunks_parallel(
            chunks, pass_name, template, system_prompt, config, repo_root,
            on_tool_call, known_patterns, pass_focus, diff_context_text,
        )
    else:
        return _run_chunks_sequential(
            chunks, pass_name, template, system_prompt, config, repo_root,
            on_tool_call, known_patterns, pass_focus, diff_context_text,
        )


def _run_chunks_parallel(
    chunks: list[list[FileDiff]],
    pass_name: str,
    template: CodeReviewTemplate,
    system_prompt: str,
    config: Config,
    repo_root: str,
    on_tool_call: Callable[[str, dict], None] | None = None,
    known_patterns: str = "",
    pass_focus: str = "",
    diff_context_text: str = "",
) -> ReviewResult:
    """Run chunks concurrently using a thread pool."""
    num_chunks = len(chunks)
    max_workers = min(config.max_parallel_workers, num_chunks)
    console.print(f"  [dim]{num_chunks} chunks (parallel, {max_workers} workers)[/dim]")

    # Pre-build chunk diffs and log file names
    chunk_diffs: list[str] = []
    for i, chunk in enumerate(chunks):
        chunk_files = [f.path for f in chunk]
        console.print(f"    [dim]Chunk {i + 1}/{num_chunks}: {', '.join(chunk_files[:3])}{'...' if len(chunk_files) > 3 else ''}[/dim]")
        chunk_diffs.append("\n".join(_reconstruct_file_diff(f) for f in chunk))

    # Submit all chunks to thread pool
    results: list[ReviewResult | None] = [None] * num_chunks
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_idx = {}
        for i, (chunk, chunk_diff) in enumerate(zip(chunks, chunk_diffs)):
            future = executor.submit(
                _review_chunk,
                chunk, chunk_diff, template, system_prompt, config, repo_root,
                on_tool_call,
                known_patterns=known_patterns,
                pass_context=pass_focus,
                prior_findings="",  # no cross-chunk context in parallel
                diff_context=diff_context_text,
            )
            future_to_idx[future] = i

        for future in as_completed(future_to_idx):
            idx = future_to_idx[future]
            try:
                result = future.result()
                results[idx] = result
                console.print(f"    [dim]Chunk {idx + 1}/{num_chunks} done → {len(result.findings)} findings[/dim]")
            except Exception as e:
                console.print(f"    [red]Chunk {idx + 1}/{num_chunks} failed: {e}[/red]")
                results[idx] = ReviewResult(reasoning_log=f"Chunk {idx + 1} failed: {e}")

    # Filter out None (shouldn't happen but be safe)
    valid_results = [r for r in results if r is not None]
    return _merge_results(valid_results, pass_labels=[f"{pass_name} chunk {i+1}" for i in range(num_chunks)])


def _run_chunks_sequential(
    chunks: list[list[FileDiff]],
    pass_name: str,
    template: CodeReviewTemplate,
    system_prompt: str,
    config: Config,
    repo_root: str,
    on_tool_call: Callable[[str, dict], None] | None = None,
    known_patterns: str = "",
    pass_focus: str = "",
    diff_context_text: str = "",
) -> ReviewResult:
    """Run chunks sequentially with cross-chunk context passing."""
    num_chunks = len(chunks)
    console.print(f"  [dim]{num_chunks} chunks (sequential)[/dim]")
    results = []
    all_prior_findings: list[Finding] = []

    for i, chunk in enumerate(chunks):
        chunk_files = [f.path for f in chunk]
        console.print(f"    [dim]Chunk {i + 1}/{num_chunks}: {', '.join(chunk_files[:3])}{'...' if len(chunk_files) > 3 else ''}[/dim]")

        # Build accumulated summary from ALL prior chunks
        accumulated_findings_summary = ""
        if all_prior_findings:
            lines = [f"- [{f.severity.value}] {f.title} ({f.file}:{f.line_start})" for f in all_prior_findings]
            accumulated_findings_summary = (
                "## Prior Chunk Findings\n\n"
                "The following issues were found in earlier chunks of this same review pass. "
                "Be aware of these when analyzing the current chunk — they provide context but "
                "do NOT re-report them unless you find additional evidence:\n\n"
                + "\n".join(lines)
            )

        chunk_diff = "\n".join(_reconstruct_file_diff(f) for f in chunk)
        result = _review_chunk(
            chunk, chunk_diff, template, system_prompt, config, repo_root,
            on_tool_call, known_patterns=known_patterns, pass_context=pass_focus,
            prior_findings=accumulated_findings_summary,
            diff_context=diff_context_text,
        )
        results.append(result)
        all_prior_findings.extend(result.findings)

        console.print(f"    [dim]→ {len(result.findings)} findings[/dim]")

    return _merge_results(results, pass_labels=[f"{pass_name} chunk {i+1}" for i in range(num_chunks)])


# --- Main entry point ---

def review_diff(
    diff_text: str,
    config: Config,
    repo_root: str,
    on_tool_call: Callable[[str, dict], None] | None = None,
    diff_context: DiffContext | None = None,
) -> ReviewResult:
    """Run a multi-pass ensemble review at 3 chunk granularities.

    Pass 1 (fine):   small chunks → deep line-level bugs
    Pass 2 (medium): medium chunks → cross-file patterns
    Pass 3 (coarse): large chunks → architectural issues

    Findings are deduplicated across passes, keeping the best version.
    """
    parsed = parse_diff(diff_text)
    if not parsed.files:
        return ReviewResult(reasoning_log="No changes found in diff.")

    console.print(f"[dim]Reviewing {len(parsed.files)} changed files...[/dim]")
    console.print(f"[dim]{parsed.summary()}[/dim]\n")

    # F3: Load known patterns relevant to changed files
    known_patterns_text = ""
    try:
        store = PatternStore(config.get_memory_path())
        relevant_patterns = store.find_relevant(parsed.changed_files)
        if relevant_patterns:
            console.print(f"[dim]Found {len(relevant_patterns)} known patterns for changed files[/dim]")
            known_patterns_text = format_patterns_for_template(relevant_patterns)
            # Record hits
            store.record_hits([p.id for p in relevant_patterns])
    except Exception:
        pass  # Memory is optional; don't fail the review

    context_text = diff_context.format_for_template() if diff_context else ""

    template = CodeReviewTemplate()
    system_prompt = template.build_system_prompt()

    total_diff_size = len(diff_text)

    # Determine which passes are useful (skip if chunk size >= total diff)
    passes_to_run = []
    seen_chunk_counts = set()
    for pc in PASS_CONFIGS:
        chunks = _chunk_files(parsed.files, pc["chunk_chars"])
        chunk_count = len(chunks)
        if chunk_count not in seen_chunk_counts:
            passes_to_run.append(pc)
            seen_chunk_counts.add(chunk_count)

    if len(passes_to_run) == 1:
        # Small diff — single pass is enough
        console.print("[bold blue]Starting semi-formal reasoning review...[/bold blue]\n")
        result = _run_single_pass(
            parsed.files, diff_text, passes_to_run[0]["chunk_chars"],
            passes_to_run[0]["name"], passes_to_run[0]["label"],
            template, system_prompt, config, repo_root, on_tool_call,
            known_patterns=known_patterns_text,
            pass_focus=passes_to_run[0].get("focus", ""),
            diff_context_text=context_text,
        )
        return _maybe_calibrate(result, diff_text, config, repo_root)

    console.print(f"[bold blue]Multi-pass ensemble review — {len(passes_to_run)} passes at different granularities[/bold blue]\n")

    pass_results = []
    pass_labels = []
    for pc in passes_to_run:
        console.print(f"[bold]Pass: {pc['label']}[/bold] (chunk size: {pc['chunk_chars'] // 1000}K chars)")
        result = _run_single_pass(
            parsed.files, diff_text, pc["chunk_chars"],
            pc["name"], pc["label"],
            template, system_prompt, config, repo_root, on_tool_call,
            known_patterns=known_patterns_text,
            pass_focus=pc.get("focus", ""),
            diff_context_text=context_text,
        )
        pass_results.append(result)
        pass_labels.append(pc["label"])

        finding_count = len(result.findings)
        console.print(f"  [dim]→ {finding_count} findings from {pc['name']} pass[/dim]\n")

    # Merge and deduplicate across all passes
    total_before = sum(len(r.findings) for r in pass_results)
    merged = _merge_results(pass_results, pass_labels)
    total_after = len(merged.findings)

    if total_before > total_after:
        console.print(f"[dim]Deduplication: {total_before} raw findings → {total_after} unique findings[/dim]\n")

    return _maybe_calibrate(merged, diff_text, config, repo_root)


MAX_USER_MESSAGE_CHARS = 600_000  # ~150K tokens; keeps request well under API limit


def _review_chunk(
    files: list[FileDiff],
    diff_text: str,
    template: CodeReviewTemplate,
    system_prompt: str,
    config: Config,
    repo_root: str,
    on_tool_call: Callable[[str, dict], None] | None = None,
    known_patterns: str = "",
    pass_context: str = "",
    prior_findings: str = "",
    diff_context: str = "",
) -> ReviewResult:
    """Review a single chunk of files."""
    # Truncate diff if the user message would exceed the API limit
    if len(diff_text) > MAX_USER_MESSAGE_CHARS:
        console.print(f"  [yellow]Warning: diff chunk ({len(diff_text):,} chars) exceeds limit, truncating to {MAX_USER_MESSAGE_CHARS:,} chars[/yellow]")
        diff_text = diff_text[:MAX_USER_MESSAGE_CHARS] + "\n\n... [truncated — diff too large for single API call]\n"

    user_message = template.build_user_message(
        diff=diff_text,
        known_patterns=known_patterns,
        diff_context=diff_context,
        pass_context=pass_context,
        prior_findings=prior_findings,
    )

    raw_response = run_agent_loop(
        system_prompt=system_prompt,
        user_message=user_message,
        config=config,
        repo_root=repo_root,
        on_tool_call=on_tool_call,
    )

    parsed_result = template.parse_response(raw_response)
    return ReviewResult.from_parsed(parsed_result, raw_response=raw_response)
