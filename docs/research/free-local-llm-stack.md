> **Provenance.** Verbatim copy of `reports/Free local LLM stack for RAG.md` (a gitignored deep-research output,
> produced 2026-12-22, absent from fresh worktrees), copied here by lane P0-B on 2026-12-22 so the evidence behind
> [ADR-0013](../adr/0013-local-first-free-llm-stack.md) and [ADR-0014](../adr/0014-remote-llm-egress-and-gemini-eval-judge.md)
> is reviewable. Only this header was added; the body below is unedited. Nearly every number in it is vendor-reported
> and was **not** re-measured on this project's hardware or corpus. Items the plan treats as unverified are re-checked
> in the lanes named in [the plan](../plans/free-local-stack.md) (P1-N, P3-NH, P4-N).
>
> ### Do-not-cite list
>
> These claims were refuted or contested by the report's own adversarial verification (vote counts in parentheses).
> Do not quote them in any project document, ADR, README or interview material:
>
> 1. MiniCheck-Flan-T5-L (0.8B) matches `gpt-4o` or a Claude judge, so it can replace a Claude judge for M8 (1-2).
> 2. Bespoke-MiniCheck-7B (77.4) matches Claude 3.5 Sonnet (77.2) (0-3). It is also too large for this hardware.
> 3. LettuceDetect beats prompted LLM judges, RAGAS and TruLens on RAGTruth as stated, and the "14.8% improvement" reads as
>    13.8 points absolute rather than relative (0-3 and 1-2).
> 4. "Models of 7B parameters or fewer fail 85-100% of the time even with an oracle passage" (0-3), and "context use is the
>    main bottleneck below 7B" (1-2). Only the weaker claim that added context can destroy previously correct parametric
>    answers survived, and only as a medium-confidence, single-preprint signal (finding 3, verified 2-1).
> 5. "Hallucination detectors, LLM judges included, are near chance (about 50% balanced accuracy) on FaithBench" (0-3).
>    This may be used only as a caution that judges are imperfect, never as a measured fact.
> 6. Do not present the Vectara leaderboard scores (scored by the commercial HHEM-2.3) as reproducible with the open
>    HHEM-2.1-Open. They are a relative ranking signal only (finding 2).
> 7. Do not describe HHEM-2.1-Open as held-out on RAGTruth. A search snippet suggests part of that train split was used
>    in training; this was not verified (finding 6).
>
> ---

# Free local LLM stack for RAG

_Deep-research workflow run 2026-12-22 (5 angles, 24 sources fetched, 118 claims extracted, 25 verified by 3-vote adversarial check, 18 confirmed, 7 refuted). Question: how to make Need-to-Know RAG free to run with no Claude or paid API keys, on a Windows 11 laptop with 7.7 GB RAM and an RTX 3050 (4 GB)._

## Summary

For the answer step, run a local open-weight model behind an OpenAI-compatible server. The best-supported choice is Qwen3-4B at 4-bit, served by Ollama or llama.cpp with JSON-schema-constrained output. A schema such as {answer, citations[], refused} guarantees the shape of the reply, not that it is faithful. Do not use the Gemini free tier or any hosted free tier for authorised chunks. Google's own terms say unpaid-tier prompts and responses are used to improve products, human reviewers may read them, and users should not submit confidential data. That breaks the need-to-know premise. Replace the Claude judge for M8 with a CPU groundedness checker, HHEM-2.1-Open (Apache-2.0, 110M parameters), as the main free metric. Treat it as indicative: it trails a GPT-4o judge by about 11 balanced-accuracy points in Vectara's own paper. Add Prompt Guard 2 as an OR'd injection detector, but validate it on the project's own chunks, because benchmark scores transfer poorly. Only angles 1-3 have surviving evidence. Angle 4 (connector ACL sync) and angle 5 (Windows stack without Docker, CI, free hosting) have no verified claims and remain unresearched.

## Findings (ranked by confidence)

### 1. [medium] Qwen3-4B is the best-evidenced ~4B candidate for the local answer model among the models Vectara tested. It scores a 5.7% hallucination rate and a 99.9% answer rate, against Phi-4-mini-instruct at 23.5% and Gemma-3-4b-it at 6.4% (but only a 67.3% answer rate). Treat this as a shortlist signal, not proof it suits cited, refusal-capable RAG QA.

**Evidence:** Verified 3-0 against the primary leaderboard README, dated 30 Nov 2026. Ranking holds across HHEM versions (HHEM-2.1 mirror: Qwen3-4B 2.7%, Gemma-3-4B 3.7%). Caveats: vendor-produced numbers on a private dataset (about 7,700 articles), a short-document summarisation task rather than QA with citations, and a 99.9% answer rate says nothing about refusing when the answer is absent. Llama 3.2 3B, SmolLM3 and Qwen3-4B-Instruct-2507 were not seen in the filtered query, so 'strongest' only holds among tested models. Ministral-3b-2410 scored 7.3%, while ministral-3-3b-2512 scored 24.2%.

**Sources:** <https://raw.githubusercontent.com/vectara/hallucination-leaderboard/main/README.md>, <https://huggingface.co/vectara/hallucination_evaluation_model>

### 2. [high] Leaderboard scores come from HHEM-2.3, a commercial Vectara model. A free local pipeline cannot reproduce them exactly. The open HHEM-2.1-Open is an older, weaker sibling under Apache-2.0 (the licence is on the model card, not the README).

**Evidence:** Verified 3-0. The README names HHEM-2.3 as the scorer and links the open variant. The HF card gives Apache-2.0 for 2.1-Open and says 2.3 is available only on Vectara's platform. Use leaderboard numbers for relative ranking only.

**Sources:** <https://raw.githubusercontent.com/vectara/hallucination-leaderboard/main/README.md>, <https://huggingface.co/vectara/hallucination_evaluation_model>

### 3. [medium] Small models can get worse when given context. In one study, adding retrieved context, even an oracle passage, destroyed 42-100% of previously correct parametric answers. Known answers lost, oracle / noisy retrieval: Qwen2.5-1.5B 57.0 / 64.0%, 3B 45.6 / 53.6%, 7B 41.6 / 51.2%. The 360M figure of 100% rests on 11 questions. Evaluate the answer model with and without retrieval and do not assume grounding helps.

**Evidence:** Verified 2-1 (one dissent). Single-author, unreviewed v1 preprint, March 2026. Scored with exact match on NQ-Open and HotpotQA, extractive QA only, 4-bit Qwen2.5 and SmolLM2 (older models). Oracle versus noisy retrieval is not significantly different below 7B (1.5B p=0.26, 3B p=0.07), so that ordering is not established. The stronger sibling claims from this paper were refuted: that the 85-100% oracle-failure rate on unknown questions holds, and that context use is the main bottleneck. Do not cite those.

**Sources:** <https://arxiv.org/abs/2603.11513>

### 4. [high] Structured output is available locally. Ollama's native API takes a JSON schema in the `format` field. Its OpenAI-compatible /v1 endpoint accepts `response_format`, so an OpenAI-style client can target a local server. Use it to force {answer, citations[], refused}. A schema guarantees shape, not faithfulness, so a separate groundedness check is still needed.

**Evidence:** Verified 3-0 for both claims against official docs. Docs advise also putting the schema in the prompt and using temperature 0. Ollama Cloud does not enforce schemas, but local servers do (Pydantic docs describe llama.cpp grammar-constrained decoding, Ollama 0.5.0 or later). gpt-oss models have reported non-compliant JSON (ollama#11691), which is not relevant to 3-4B Qwen or Llama models. Nothing in the surviving claims covers llama.cpp or LM Studio directly.

**Sources:** <https://docs.ollama.com/capabilities/structured-outputs>

### 5. [high] Do not use the Gemini API free (unpaid) tier for authorised document chunks. Google uses submitted content and responses to improve and develop its products and ML technologies. Human reviewers may read, annotate and process inputs and outputs, with the data first disconnected from the account, API key and project. Google's terms say not to submit sensitive, confidential or personal information. EEA, Switzerland and UK users are the exception: Paid-Services data terms apply to them even on free quota.

**Evidence:** Three claims, each verified 3-0 against the primary terms page (redirect from ai.google.dev/gemini-api/terms, effective 23 Mar 2026), with archived 2025 versions showing the same wording. This is the only hosted free tier verified in this run. Groq, OpenRouter, Hugging Face Inference and Cloudflare Workers AI terms were not covered by surviving claims.

**Sources:** <https://aistudio.google.com/docs/terms>

### 6. [medium] A CPU-sized groundedness checker is a viable free replacement for the Claude judge on faithfulness, with a known accuracy gap. HHEM-2.1-Open is Apache-2.0, built on flan-t5-base, about 110M parameters, under 600 MB RAM at fp32, and about 1.5 s for a 2k-token input on a modern x86 CPU. On RAGTruth-QA it scores 74.28% balanced accuracy and 60.00% F1, level with zero-shot GPT-4 06-13 (74.11% / 57.78%) and far above GPT-3.5-Turbo (56.16%). On Vectara's four-dataset paper benchmark it averages 65.8% summary-wise balanced accuracy, against 76.6% for zero-shot GPT-4o with the FACTS prompt, a gap of about 11 points. The gap is about 8 points excluding the FaithBench column, which is biased against HHEM.

**Evidence:** Three claims verified 3-0, all against vendor-authored primary sources (model card, Vectara/Waterloo paper), so every figure is vendor-reported. Caveats: the model needs trust_remote_code=True and a one-time tokenizer download from google/flan-t5-base. A third-party ONNX export exists but is unofficial. The 1.5 s CPU figure has no independent i5-12450H measurement. The GPT baselines are old versions. A search snippet suggests HHEM-2.1-Open was partly trained on the RAGTruth train split, which would make those scores not cleanly held out; this was not verified. Treat it as a regression and trend metric, not an absolute accuracy score for M8.

**Sources:** <https://huggingface.co/vectara/hallucination_evaluation_model>, <https://arxiv.org/html/2505.04847v2>

### 7. [medium] Other small checkers are plausible alternatives to evaluate. FactCG-DeBERTa-L (0.4B) averages 75.6 on LLM-AggreFact with 82.3 on RAGTruth. That ties Qwen2.5-72B-Instruct (75.6 / 81.9) and is near gpt-4o-2024-05-13 (75.9 / 84.3). LettuceDetect is a 150M (base) or 396M (large) ModernBERT token-level hallucination detector, MIT-licensed. Its paper reports about 30-60 examples per second on a single GPU and no CPU numbers. LettuceDetect is attractive because it flags unsupported spans, which suits per-citation checks.

**Evidence:** Both claims verified 3-0. The FactCG row was reproduced exactly from the leaderboard. The gpt-4o entry is the old 2024-05-13 snapshot, and FactCG's own paper reports a different number (77.2) under tuned thresholds. FactCG's licence was not verified. LettuceDetect's size and licence come from the paper and HF card, and its throughput is author-reported with the GPU unnamed. Bespoke-MiniCheck-7B (77.4) tops FactCG but is too large for this hardware. Surviving claims said nothing about MiniCheck-Flan-T5-L accuracy, AlignScore, or CPU latency of FactCG.

**Sources:** <https://llm-aggrefact.github.io/>, <https://arxiv.org/html/2502.17125v1>

### 8. [medium] Local LLM judges are weak and uneven, so use them only as a secondary signal. Flow-Judge-v0.1 (3.8B, Phi-3.5-mini base, Apache-2.0, official GGUF and AWQ, context cut to 8,192) needs at least 4 GB VRAM and 8 GB RAM per its card. That is at the limit of the RTX 3050 4 GB / 7.7 GB machine, and it would compete with the answer model and the rest of the stack. Vendor-reported RAGTruth F1: QA 0.894 (gpt-4o-mini 0.893, Llama-3.1-8B 0.910) but Data-to-Text only 0.341 (gpt-4o-mini 0.569). Giving a judge human-annotated in-domain examples helps a lot: FaithJudge with o3-mini-high reaches 84.0% balanced accuracy on FaithBench versus 68.8% zero-shot. That judge is paid and the examples are for the same article, so it is not a free recipe.

**Evidence:** Three claims verified 3-0. Flow-Judge's own card was checked, with no sample sizes or variance, and 0.894 versus 0.893 is within noise. Its Data-to-Text recall is 0.249 against precision 0.541. The FaithJudge setup is close to leakage (peer summaries of the same article) and the best judge is a proprietary OpenAI model. Prometheus 2, Selene Mini and granite-guardian were not covered by surviving claims. Related claims were refuted, including that detectors were near chance on FaithBench (0-3), so do not assert that.

**Sources:** <https://huggingface.co/flowaicom/Flow-Judge-v0.1>, <https://arxiv.org/html/2505.04847v2>

### 9. [medium] Add Meta Prompt Guard 2 as an OR'd detector next to the TF-IDF+LogReg classifier, but measure it on the project's own retrieved chunks. In a Table 2 comparison it has near-zero false positives on benign tool outputs: 22M is 0.0% on AgentDojo and 0.0% on tau-bench, 86M is 0.6% and 0.0%. Detection at 1% FPR on AgentDojo-Matched is 60.9% (22M) and 69.4% (86M). On BIPIA it is only 31.7% (22M) and 10.4% (86M). Benchmark rankings transfer poorly: the best BIPIA detector catches 2% of AgentDojo injections at 1% FPR, and a detector catching 72% on AgentDojo catches 15% on tau-bench.

**Evidence:** Both claims verified 3-0 on the arXiv abstract plus the HTML/PDF tables of one paper. It is single-author, non-peer-reviewed (Oct 2026, 15 detectors plus 2 LLM judges). Thresholds are calibrated on the same benign set they are scored on, which flatters the detectors. Attacks are static templates, so detection is an upper bound against an adaptive attacker. The paper reports no confidence intervals for Prompt Guard 2. The 'closest to RAG chunks' framing of BIPIA is the claim author's reading. Meta's own figures (97.5% for 86M, 88.7% for 22M at 1% FPR) use a different test set. Licence, HF gating, ONNX latency, PIGuard, ProtectAI deberta-v3 and NotInject over-defence were not verified.

**Sources:** <https://arxiv.org/abs/2610.03448>

## Caveats

Coverage is uneven. Surviving verified claims cover only parts of angles 1-3. Angle 4 (Drive/SharePoint/Confluence/Slack/Notion ACLs, change feeds, IdP groups vs OpenFGA usersets, Onyx/Glean/Copilot/Elastic/Amazon Q) and angle 5 (native Windows Postgres+pgvector, OpenFGA binary, Redis alternatives, WSL2 overhead, GitHub Actions, free demo hosting) have no verified claims at all. Recommendations there would be unsupported, so research them next. Within angle 1, the Ollama vs llama.cpp vs LM Studio comparison, tokens per second and context length on 4 GB VRAM, model licences (including Qwen3-4B's), prompt-injection robustness of small models, and every hosted free tier except Gemini are also unverified. Within angle 2, RAGAS/DeepEval/TruLens pitfalls and deterministic citation metrics are unverified. Within angle 3, spotlighting and sandwiching effect sizes, contextual chunk headers and red-team tools (promptfoo, garak, PyRIT) are unverified. Nearly all accuracy, latency and RAM figures are vendor-reported (Vectara, Flow AI, LettuceDetect authors, Meta). Several sources are single-author preprints without peer review. Seven claims were refuted or contested and are excluded. The claims about MiniCheck-Flan-T5-L matching gpt-4o, Bespoke-MiniCheck-7B matching Claude 3.5 Sonnet, and LettuceDetect beating prompted LLM judges and RAGAS (votes 0-3 to 1-2) should not be used. Time-sensitivity: the leaderboard and terms pages are dated Nov 2026 and Mar 2026, and the Gemini terms may be reworded again. Models older than Qwen3 may be outdated, and no newer local judge or detector was checked. On privacy: HHEM, LettuceDetect, FactCG and Prompt Guard 2 run locally, so the 'model never sees forbidden text' principle is preserved. Any hosted free tier, Gemini above all, breaks it.

## Open questions

- How well do Qwen3-4B (and Qwen3-4B-Instruct-2507, Llama 3.2 3B, SmolLM3, Granite) do on this project's own task: grounded QA with source-handle citations and refusal when the answer is absent, at 4-bit on 4 GB VRAM next to Postgres, OpenFGA and the embedder? Tokens per second and usable context length are also unmeasured.
- Which free tool is the best runtime on Windows without Docker (Ollama vs llama-server vs LM Studio), and what is the measured CPU latency of HHEM-2.1-Open, LettuceDetect and Prompt Guard 2 (ONNX) on an i5-12450H, including their HF gating and licence terms?
- How do Google Drive, SharePoint/OneDrive, Confluence, Slack and Notion expose ACLs and change feeds, and how should groups map into OpenFGA (usersets or flattened users)? How do Onyx, Glean and Microsoft Copilot sync and enforce permissions and propagate deletes? None of this was verified.
- Can the native Windows stack (Postgres 17 + pgvector, OpenFGA binary, inline queue or Redis alternative) and free CI/hosting (GitHub Actions service containers, Hugging Face Spaces, Neon/Supabase) be set up within 7.7 GB RAM and free-tier limits? None of this was verified.

## Refuted claims (do not cite)

- (0-3) Instruction-tuned models of 7B parameters or fewer (SmolLM2-360M, Qwen2.5-1.5B/3B/7B, Llama-3.1-8B), when given an oracle passage that contains the answer, fail to extract the correct answer 85-100% of the time on questions they cannot answer from parametric knowledge. Oracle exact-match accuracy on these 'unknown' questions was 0.0% at 360M, 10.0% for Qwen2.5-1.5B, 12.8% for Qwen2.5-3B and 14.6% for Qwen2.5-7B. Caveats: scoring is strict exact match on NQ-Open and HotpotQA (about 756 corpus-matched questions), local models ran in 4-bit NF4, and this is a single preprint that may not be peer reviewed. <https://arxiv.org/abs/2603.11513>
- (1-2) Below about 7B parameters, the main RAG bottleneck is the model's use of context rather than retrieval quality. Of 2,588 oracle failures, the most common failure mode was 'irrelevant generation', where the model ignores the provided context. For this project, that implies a 3-4B local answer model needs answer-grounding checks and evaluation, because better retrieval or reranking alone will not fix it. <https://arxiv.org/abs/2603.11513>
- (1-2) MiniCheck-Flan-T5-L, a 0.8B groundedness checker, averages 75.0 across the 11 LLM-AggreFact datasets. That is about the same as gpt-4o-2024-05-13 (75.9) and higher than Llama-3.3-70B-Instruct (74.5) and Llama-3.1-405B-Instruct (74.4). A sub-1B model that runs on CPU could replace a Claude or GPT judge for faithfulness checks. <https://llm-aggrefact.github.io/>
- (0-3) Bespoke-MiniCheck-7B averages 77.4, slightly above Claude-3.5 Sonnet at 77.2. On RAGTruth it scores 84.0 against Claude-3.5 Sonnet's 86.1. An open 7B checker roughly matches the Claude judge the project originally planned to use. <https://llm-aggrefact.github.io/>
- (0-3) LettuceDetect-large-v1 (ModernBERT token classifier) reaches 79.22% example-level F1 on RAGTruth. The authors call this a 14.8% improvement over Luna (65.4%); that is a relative gain, about 13.8 points absolute. The fine-tuned Llama-3-8B RAG-HAT model still scores higher at 83.9%. These are author-reported numbers. <https://arxiv.org/html/2502.17125v1>
- (1-2) On RAGTruth example-level F1, the small encoder models beat prompted LLM judges and common eval frameworks: lettucedetect-base-v1 76.07%, gpt-4-turbo prompt 63.4%, TruLens Groundedness 60.4%, RAGAS Faithfulness 52.0%. This supports a free local groundedness checker in place of an LLM-as-judge. <https://arxiv.org/html/2502.17125v1>
- (0-3) On FaithBench, current hallucination detectors, LLM-as-judge classification included, came close to chance (about 50% balanced accuracy). Neither a free local judge nor a paid one should be trusted blindly for faithfulness metrics such as M8. <https://arxiv.org/html/2505.04847v2>

## Sources consulted

- <https://raw.githubusercontent.com/vectara/hallucination-leaderboard/main/README.md> (primary; Local answer step on 4 GB VRAM (runtimes, small models, free hosted tiers))
- <https://arxiv.org/abs/2603.11513> (primary; Local answer step on 4 GB VRAM (runtimes, small models, free hosted tiers))
- <https://docs.ollama.com/capabilities/structured-outputs> (primary; Local answer step on 4 GB VRAM (runtimes, small models, free hosted tiers))
- <https://aistudio.google.com/docs/terms> (primary; Local answer step on 4 GB VRAM (runtimes, small models, free hosted tiers))
- <https://llm-aggrefact.github.io/> (primary; Free answer-quality evaluation replacing Claude LLM-as-judge)
- <https://huggingface.co/vectara/hallucination_evaluation_model> (primary; Free answer-quality evaluation replacing Claude LLM-as-judge)
- <https://arxiv.org/html/2502.17125v1> (primary; Free answer-quality evaluation replacing Claude LLM-as-judge)
- <https://arxiv.org/html/2505.04847v2> (primary; Free answer-quality evaluation replacing Claude LLM-as-judge)
- <https://huggingface.co/flowaicom/Flow-Judge-v0.1> (primary; Free answer-quality evaluation replacing Claude LLM-as-judge)
- <https://oneuptime.com/blog/post/2026-08-31-ragas-local-llm-invalid-json/markdown> (blog; Free answer-quality evaluation replacing Claude LLM-as-judge)
- <https://arxiv.org/abs/2610.03448> (primary; Injection detectors and prompt hardening for small models)
- <https://arxiv.org/html/2606.18530> (primary; Injection detectors and prompt hardening for small models)
- <https://huggingface.co/meta-llama/Llama-Prompt-Guard-2-22M> (primary; Injection detectors and prompt hardening for small models)
- <https://arxiv.org/abs/2609.15017> (primary; Injection detectors and prompt hardening for small models)
- <https://developers.google.com/workspace/drive/api/guides/about-changes> (primary; Connector permission sync and source ACL enforcement)
- <https://learn.microsoft.com/en-us/graph/api/driveitem-delta?view=graph-rest-1.0> (primary; Connector permission sync and source ACL enforcement)
- <https://docs.onyx.app/admins/connectors/overview.md> (primary; Connector permission sync and source ACL enforcement)
- <https://docs.aws.amazon.com/amazonq/latest/qbusiness-ug/googledrive-v2-acl-crawling.html> (primary; Connector permission sync and source ACL enforcement)
- <https://github.com/pgvector/setup-pgvector> (primary; Free native Windows stack without Docker, plus free CI and hosting)
- <https://api.github.com/repos/openfga/openfga/releases/latest> (primary; Free native Windows stack without Docker, plus free CI and hosting)
- <https://github.com/andreiramani/pgvector_pgsql_windows/releases> (secondary; Free native Windows stack without Docker, plus free CI and hosting)
- <https://microsoft.github.io/garnet/docs/commands/api-compatibility> (primary; Free native Windows stack without Docker, plus free CI and hosting)
- <https://neon.com/docs/introduction/free-plan> (primary; Free native Windows stack without Docker, plus free CI and hosting)
- <https://huggingface.co/docs/hub/en/spaces-overview> (primary; Free native Windows stack without Docker, plus free CI and hosting)
