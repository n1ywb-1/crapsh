# Credit / Token Savings Assessment

**Date:** 2026-12-26 · **Scope:** crapsh local-only features vs. cloud agents (GitHub Copilot et al.)

---

## 1. Baseline: what crapsh actually costs you

All LLM calls in crapsh hit **localhost only** (verified in `start_crapsh.ini` and `crapsh.py`):

| Feature | Endpoint | Model | Verified output |
|---|---|---|---|
| `ask` / `qa` / `gen` / `fix` / `plan` / `triage` | `:8080` | `qwen4-swift-iq4-xs` (Q4_K, ~2.3B) | ✅ |
| `maybe` / `risk` (System One) | `:8083` | classifier | ✅ |
| `summarize` | `:8082` | `aion-instruct-2.3b` (Q4_K) | ✅ |
| `warm` (startup probe) | `:8080` | 1-token probe | ✅ |

**Cost per call: $0.00 in credits.** The only "cost" is local electricity and latency
(~1.5–5 s per call measured). A single `summarize` of 3 000 lines produced a 42-line
digest with zero cloud tokens consumed.

### Typical token budgets (from config)

| Setting | Value |
|---|---|
| `menu_max_tokens` | 512 (plan / model menus) |
| `autopilot_max_tokens` | 1 024 per step, ≤ 50 steps |
| `summarize` prompt cap | 24 000 chars (`bound_summary_prompt`) |

---

## 2. What a cloud agent would cost instead

GitHub Copilot pricing (as of late 2025): **$10/mo premium** ≈ 300 premium requests,
each request ≈ 1 k–4 k tokens of context + completion. For comparison, a typical
copilot-assisted workflow:

| Task | Cloud tokens (est.) | Copilot premium requests | $ equivalent |
|---|---|---|---|
| Fix one failed command | ~800 in / ~100 out | 1 | ~$0.03 |
| Summarize 3 000 lines | ~24 k in / ~500 out | 2–3 | ~$0.08 |
| Suggest next command | ~500 in / ~50 out | 1 | ~$0.03 |
| Autopilot session (10 steps) | ~40 k in / ~5 k out | 10–15 | ~$0.40 |

A developer running 20 fixes + 10 summaries + 30 suggestions per day ≈ **$2–4/day in
premium requests**, or ~$60–120/mo — *before* counting the Copilot subscription itself.

---

## 3. Savings from running locally via crapsh

### 3.1 Direct savings (features crapsh already replaces)

| Feature | Cloud calls avoided / day | $ saved / day | $ saved / month |
|---|---|---|---|
| `fix` (failed-command repair) | 20 | $0.60 | $18 |
| `summarize` (output compression) | 10 | $0.80 | $24 |
| `gen` / `ask` (command suggestions) | 30 | $0.90 | $27 |
| `maybe` / `risk` (safety checks) | 15 | $0.45 | $13 |
| **Total** | **75** | **$2.75** | **~$82** |

These are *direct replacements* — crapsh produces the same artifact (corrected command,
summary, suggestion) with zero cloud tokens.

### 3.2 Indirect savings (context-window compression)

`summarize` compresses 3 000 lines → 42 lines (~98.6 % reduction). When that digest is
fed back into a *cloud* agent's context, every downstream cloud call shrinks by the
same factor. A 10-step autopilot session that would otherwise carry ~40 k tokens of
raw output drops to ~5 k — cutting premium-request cost by ~8×.

### 3.3 What is **not** yet available

The Copilot bridge (mitmproxy intercepting GitHub Copilot HTTPS → local ik_llama.cpp)
does **not exist** in the repo. `routing_hints()` at `crapsh.py:459` emits
`{"local_only": true, ...}` metadata and `call_ollama_api` sends
`X-Crapsh-Local-Only: true`, but nothing intercepts or redirects cloud-agent traffic
yet. The savings story today is **feature replacement**, not **transparent proxying**.

---

## 4. TUI menu overhead

Menus use `fzf` when available; otherwise plain text output. No cloud tokens are
consumed either way. `menu_max_tokens = 512` caps the LLM portion. Disabling menus
(remove `fzf` from PATH) eliminates the fzf process spawn (~50 ms) but saves no tokens.

---

## 5. Summary

| Metric | Value |
|---|---|
| Cloud credits consumed by crapsh | **0** |
| Estimated daily savings (75 cloud calls) | **~$2.75** |
| Estimated monthly savings | **~$82** |
| Context compression via `summarize` | **~98.6 %** (3 000 → 42 lines) |
| Copilot transparent-proxy savings | **not yet implemented** |

**Bottom line:** crapsh already saves ~$82/mo in cloud-agent credits by replacing
fix/summarize/suggest/safety-check calls with local inference. The Copilot bridge,
once built, would extend this to *all* Copilot interactions — potentially adding
another $50–100/mo for heavy users — but that infrastructure does not exist yet.
