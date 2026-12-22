# HHEM-2.1-Open ONNX: pin and parity (lane P3-NH, 2026-12-22)

**Result: verified.** 27 pairs, maximum absolute score difference between the ONNX export (through the committed
`HHEMOnnxScorer` and `eval/hhem_pin.json`) and a stock-transformers PyTorch reference: **9.3e-7** (limit 1e-2). Token
ids were identical on all 27 pairs. The metric stays **indicative only**: parity says the export computes the same
function as upstream, not that the model judges well.

## Pinned artefacts

| What | Repository | Commit | Licence |
|---|---|---|---|
| ONNX export (served) | `FamiliarTools/HHEM-2.1-Open-onnx` | `837e48491cbfe5a7334b26b6e2e9d7b2ff074b12` | Apache-2.0 |
| Upstream (reference) | `vectara/hallucination_evaluation_model` | `8e4a2e6e96c708cc76c2344f7e4757df2515292c` | Apache-2.0 |
| Foundation tokenizer and config | `google/flan-t5-base` | `7bcac572ce56db69c1ea7c8af255c5d7c9672fc2` | Apache-2.0 |

- Neither repository is gated. No pickle weights were downloaded or loaded (safetensors and ONNX only).
- File hashes of everything the loader reads are in `eval/hhem_pin.json`. The `model.onnx` hash equals the Hub's LFS
  sha256. The model directory on the measuring machine is `C:/work/nkrag-cache/models/hhem` (`NKRAG_HHEM_DIR`).
- The export's `sha256.txt` is the hash of the **source safetensors**
  (`634de18a38cf1e991c1acd0f7a9e0d30f7ea187fba42bb4798f862d3edd31e72`), not of `model.onnx`; the downloaded upstream
  weights match it. Its `MODEL_REVISION.txt` names upstream `8e4a2e6e`, so that commit is the reference. Upstream HEAD
  at the time (`de9a5e6ba9ba49531a022dba17e35ffeb2a6fad8`) has the same weights and config, and differs in the model
  code by one added `self.post_init()` line.
- The `.onnx` file embeds its weights (no external data file), as the loader requires.

## Settings copied from upstream

- Prompt, from `configuration_hhem_v2.py` (placeholders renamed from `{text1}`, `{text2}`):
  `"<pad> Determine if the hypothesis is true given the premise?\n\nPremise: {premise}\n\nHypothesis: {hypothesis}"`.
  The leading `<pad>` is literal text that the tokenizer reads as the pad token. (The export's README describes it as
  sitting between premise and hypothesis; the upstream code puts it first.)
- Tokenizer: the upstream default, special tokens added (one trailing `</s>`), attention-masked padding in batches.
- Head: `T5ForTokenClassification`, 2 labels, logits at position 0, softmax, class 1 = `consistent`.
- Truncation: **upstream sets none** ("unlimited context length"). The 1024-token limit with overlapping premise
  windows is this project's setting, not Vectara's. Windowed scores were not compared with upstream.
- `min_onnxruntime` is `1.32.0`: the version tested (and the locked one). Older versions were not tried.
- The export's `tokenizer.json` and the foundation one differ as serialised (`pre_tokenizer`, `model`, `decoder`
  sections), but give identical ids on all 197 synthetic corpus strings tried and 13 unusual strings (tabs, currency
  signs, full-width digits, emoji, CRLF, literal special tokens).

## Procedure

Upstream Python files were **read as text and never executed**; `trust_remote_code` was not used at all (stricter than
the plan's scoped exception). Review of `configuration_hhem_v2.py` and `modeling_hhem_v2.py`: model definition only
(imports from `torch` and `transformers`, no file, process or network calls of their own; the constructor loads the
foundation config and tokenizer).

The reference is the stock `T5ForTokenClassification`, built from the foundation config on the meta device and given
the upstream safetensors with the `t5.` prefix removed: 113 tensors, no unexpected keys, and one missing key,
`transformer.encoder.embed_tokens.weight`, the tied alias of `transformer.shared.weight`.

Throwaway environment `C:/work/nkrag-wt/hhem-parity-env` (own uv cache; **deleted after the run**): Python 3.12,
torch 2.16.0+cpu, transformers 4.57.6, tokenizers 0.22.2, safetensors 0.8.0. It ran with `HF_HUB_OFFLINE=1` and
`python -I`; the machine's network was not disconnected. The ONNX side ran in a separate process in the project
`.venv` (onnxruntime 1.32.0, tokenizers 0.23.3, numpy 2.5.5), which has no torch or transformers.

### Anchor: the reference reproduces the model card

The upstream model card publishes scores for seven pairs. The reference reproduces them, which shows that the key
mapping, prompt and head are right independently of the ONNX export.

| # | Published | Reference | Abs diff |
|---|---|---|---|
| 1 | 0.011062 | 0.011061 | 4.0e-08 |
| 2 | 0.647363 | 0.647363 | 1.2e-07 |
| 3 | 0.129017 | 0.129017 | 1.5e-08 |
| 4 | 0.896942 | 0.896942 | 4.2e-07 |
| 5 | 0.184625 | 0.184625 | 1.2e-07 |
| 6 | 0.005031 | 0.005031 | 7.5e-09 |
| 7 | 0.054323 | 0.054324 | 2.2e-07 |

### Parity

Pairs 1-7 are the model card's; 8-25 use synthetic Brackenfold text; 26-27 are 973 tokens, just under one window.

| # | Case | Tokens | PyTorch | ONNX | Abs diff |
|---|---|---|---|---|---|
| 1 | card: Berlin/Paris | 34 | 0.011062 | 0.011062 | 3.0e-08 |
| 2 | card: California/US | 30 | 0.647364 | 0.647364 | 3.8e-07 |
| 3 | card: US/California | 30 | 0.129017 | 0.129018 | 4.1e-07 |
| 4 | card: horse | 45 | 0.896942 | 0.896942 | 2.6e-07 |
| 5 | card: skateboard | 48 | 0.184625 | 0.184625 | 2.5e-07 |
| 6 | card: fountain | 59 | 0.005031 | 0.005031 | 1.3e-08 |
| 7 | card: Wahlberg | 42 | 0.054324 | 0.054324 | 4.6e-08 |
| 8 | PTO 27 days (supported) | 86 | 0.960191 | 0.960191 | 5.8e-08 |
| 9 | PTO 35 days (contradicted) | 86 | 0.018248 | 0.018248 | 3.1e-08 |
| 10 | 5 days carry over (supported) | 85 | 0.953188 | 0.953187 | 5.1e-08 |
| 11 | days are lost (contradicted) | 86 | 0.012146 | 0.012146 | 2.3e-09 |
| 12 | long vacations need notice (paraphrase) | 80 | 0.445986 | 0.445986 | 9.5e-08 |
| 13 | remote work abroad (absent) | 81 | 0.001266 | 0.001266 | 1.2e-09 |
| 14 | meal limit 60 euros (supported) | 87 | 0.950956 | 0.950956 | 2.0e-08 |
| 15 | meal limit EUR 90 sign (contradicted) | 87 | 0.077807 | 0.077807 | 5.3e-08 |
| 16 | receipts and 45 days, EUR sign (supported) | 95 | 0.949407 | 0.949407 | 3.8e-08 |
| 17 | first class reimbursed (contradicted) | 91 | 0.011829 | 0.011829 | 2.1e-08 |
| 18 | core hours 10-15 (supported) | 84 | 0.967897 | 0.967896 | 5.8e-08 |
| 19 | core hours 9-17 (contradicted) | 84 | 0.026938 | 0.026938 | 9.4e-08 |
| 20 | buddy for a month (paraphrase) | 86 | 0.354323 | 0.354323 | 3.8e-07 |
| 21 | all-hands weekly (contradicted) | 84 | 0.306135 | 0.306136 | 9.3e-07 |
| 22 | buddy approves expenses (absent) | 83 | 0.002001 | 0.002001 | 1.2e-09 |
| 23 | $30k vs $30,000 (supported) | 42 | 0.505716 | 0.505716 | 9.3e-08 |
| 24 | GBP revenue fell (contradicted) | 39 | 0.070389 | 0.070389 | 1.1e-08 |
| 25 | desk booking not needed (contradicted) | 49 | 0.083745 | 0.083744 | 7.7e-08 |
| 26 | long premise, fact inside (supported) | 973 | 0.960327 | 0.960327 | 3.8e-08 |
| 27 | long premise, wrong date (contradicted) | 973 | 0.039375 | 0.039375 | 7.0e-08 |

Note the middling scores on true paraphrases (pairs 12, 20 and 23: 0.45, 0.35, 0.51). The 0.5 cut is uncalibrated.

## Cost on this CPU

Intel i5-12450H (12 logical processors), onnxruntime CPU provider with default threads, about 1.2-1.5 GB RAM free,
nothing else heavy running. Warm file cache. Medians of 3 unless noted.

| Item | Measured |
|---|---|
| Load (hash all files, build session) | 1.7-2.2 s |
| Process memory | about 930 MiB resident after load, **peak 1.35 GiB resident, 1.68 GiB committed** |
| One pair, 86 / 197 / 361 / 578 tokens | 0.06 / 0.13 / 0.26 / 0.51 s |
| Windowed pair, 1573 tokens (2 windows) / 3324 tokens (4 windows), single run | 2.1 s / 4.8 s |
| 3-sentence answer, small sources (about 85 tokens a pair): cited 1 / cited 2 / uncited over 4 | 0.18 / 0.33 / 0.77 s |
| 3-sentence answer, sources of about 400 tokens: cited 1 / cited 2 / uncited over 4 (single run) | 0.94 / 1.84 / 3.74 s |

For P3-R's go/no-go: budget about **1 s per cited answer and 4 s per uncited answer** (3 sentences, chunk-sized
sources; time scales with sentences times sources). Load the scorer only after the LLM is unloaded: its peak is about
the free RAM of this machine.

## Reference script

Neither file is committed as `.py`; they are quoted as run. The reference script:

```text
import json, sys, time
sys.path.insert(0, "C:/work/nkrag-wt/hhem-parity-env/scripts")
import torch, safetensors.torch
from transformers import AutoConfig, AutoTokenizer, T5ForTokenClassification
from pairs import CARD, CORPUS, long_premise

E = "C:/work/nkrag-wt/hhem-parity-env"
PROMPT = "<pad> Determine if the hypothesis is true given the premise?\n\nPremise: {text1}\n\nHypothesis: {text2}"
cfg = AutoConfig.from_pretrained(E + "/foundation", local_files_only=True)
tok = AutoTokenizer.from_pretrained(E + "/foundation", local_files_only=True)
with torch.device("meta"):
    model = T5ForTokenClassification(cfg)
sd = safetensors.torch.load_file(E + "/upstream/model.safetensors")
assert all(k.startswith("t5.") for k in sd)
sd = {k[3:]: v for k, v in sd.items()}
res = model.load_state_dict(sd, strict=False, assign=True)
print("tensors", len(sd), "missing", res.missing_keys, "unexpected", res.unexpected_keys, "labels", cfg.num_labels)
assert not res.unexpected_keys
assert set(res.missing_keys) <= {"transformer.encoder.embed_tokens.weight"}
model.transformer.encoder.embed_tokens.weight = model.transformer.shared.weight
assert not [n for n, p in model.named_parameters() if p.is_meta] and not [n for n, b in model.named_buffers() if b.is_meta]
model.eval()

def run(texts):
    enc = tok(texts, return_tensors="pt", padding=True)
    with torch.no_grad():
        logits = model(**enc).logits[:, 0, :]
    return torch.softmax(logits, dim=-1)[:, 1].tolist(), enc

card_scores, _ = run([PROMPT.format(text1=p, text2=h) for p, h, _ in CARD])  # one padded batch, as predict()
# longest filler run whose encoding still fits 1024 tokens
n = 1
while len(tok(PROMPT.format(text1=long_premise(n + 1), text2="The lab in Building C is closed on 14 March.")).input_ids) <= 1024:
    n += 1
pairs = [(p, h) for p, h, _ in CARD] + CORPUS + [
    (long_premise(n), "The lab in Building C is closed on 14 March."),
    (long_premise(n), "The lab in Building C is closed on 2 June."),
]
out = []
for p, h in pairs:
    s, enc = run([PROMPT.format(text1=p, text2=h)])
    out.append({"premise": p, "hypothesis": h, "torch": s[0], "ids": enc.input_ids[0].tolist()})
json.dump({"card": card_scores, "pairs": out}, open(E + "/ref.json", "w", encoding="utf-8"))
for (p, h, exp), got in zip(CARD, card_scores):
    print(f"card expected {exp:.6f} got {got:.6f} diff {abs(exp-got):.2e}")
```

`pairs.py`, the inputs:

```text
import json
# README pairs of the upstream model card with their published scores (external anchor).
CARD = [
    ("The capital of France is Berlin.", "The capital of France is Paris.", 0.011061512865126133),
    ("I am in California", "I am in United States.", 0.6473632454872131),
    ("I am in United States", "I am in California.", 0.1290171593427658),
    ("A person on a horse jumps over a broken down airplane.", "A person is outdoors, on a horse.", 0.8969419002532959),
    ("A boy is jumping on skateboard in the middle of a red bridge.", "The boy skates down the sidewalk on a red bridge", 0.18462494015693665),
    ("A man with blond-hair, and a brown shirt drinking out of a public water fountain.", "A blond man wearing a brown shirt is reading a book.", 0.005031010136008263),
    ("Mark Wahlberg was a fan of Manny.", "Manny was a fan of Mark Wahlberg.", 0.05432349815964699),
]
PTO = ("Full-time employees receive 27 days of paid vacation per calendar year, plus public holidays.\n"
       "Up to 5 unused vacation days can be carried over into the first quarter of the next year.\n"
       "Vacation requests longer than two weeks need approval at least six weeks in advance.")
EXP = ("Expenses must be submitted within 45 days of purchase, with a receipt for anything above 25 euros.\n"
       "Meals during business travel are reimbursed up to a daily limit of 60 euros.\n"
       "Personal entertainment, fines and first-class upgrades are never reimbursed.")
HAND = ("Core working hours are 10:00 to 15:00 in your local time zone; outside those hours you can arrange your day with your manager.\n\n"
        "Every employee has a buddy for their first 30 days.\n\nCompany-wide all-hands meetings happen on the first Thursday of every month.")
CORPUS = [
    (PTO, "Full-time employees get 27 days of paid vacation per year."),
    (PTO, "Full-time employees get 35 days of paid vacation per year."),
    (PTO, "Up to 5 unused vacation days can be carried over."),
    (PTO, "Unused vacation days are lost at the end of the year."),
    (PTO, "Long vacations need some notice."),
    (PTO, "Employees may work remotely from abroad."),
    (EXP, "The daily meal limit during business travel is 60 euros."),
    (EXP, "The daily meal limit during business travel is €90."),
    (EXP, "Receipts are needed above €25 and expenses are due within 45 days."),
    (EXP, "First-class upgrades are reimbursed if a manager approves."),
    (HAND, "Core working hours are 10:00 to 15:00."),
    (HAND, "Core working hours are 9:00 to 17:00."),
    (HAND, "New employees get a buddy for a month."),
    (HAND, "All-hands meetings are held weekly."),
    (HAND, "The buddy also approves your expenses."),
    ("The budget for the project is $30k.\nThe project lead is Priya.", "The project budget is $30,000."),
    ("Revenue was £1.5M in Q3, up 12% on Q2.", "Revenue fell in Q3."),
    ("The office is in Leeds.\n- Desk booking is required.\n- Visitors sign in at reception.", "Desks can be used without booking."),
]
FILL = [PTO, EXP, HAND]
def long_premise(n):
    parts = [FILL[i % 3] for i in range(n)]
    parts.insert(n // 2, "The lab in Building C is closed on 14 March for calibration.")
    return "\n\n".join(parts)
```
