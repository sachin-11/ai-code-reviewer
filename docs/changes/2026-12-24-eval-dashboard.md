# Dashboard: per-PR accuracy, review detail, benchmark page

**Date:** 2026-12-24
**Status:** implemented, not yet merged or deployed
**Areas:** `dashboard/`, `service/` (API, DB), `eval/`

Pehle dashboard pe sirf numbers the: kitne reviews hue, kitna cost aaya, aur ek "Eval quality" tile jo
zyada tar "No samples judged yet" dikhata tha. Ye nahi dikhta tha ki **kis PR me kya pakda gaya**,
**AI kitna sahi tha**, aur golden dataset pe **accuracy kitni aayi**. Ab ye teeno dikhte hain.

---

## Kya naya hai

### 1. Review history me Accuracy column
- Har PR ke saamne accuracy meter dikhta hai, jaise `80% 4/5`. Iska matlab LLM judge ne 5 findings dekhi aur 4 sahi maani.
- Jis review ko judge ne grade nahi kiya, wahan "not judged" likha aata hai, `0%` nahi. Grade na hona aur 0% sahi hona do alag baatein hain.
- PR number aur "Details" button dono detail page pe le jaate hain.

### 2. Review detail page: `/reviews/<id>`
- **Header:** PR number, review ka time, commit, aur Pull request / Fix PR / Trace ke links.
- **Tiles:** Accuracy, Findings (kitne false positive), Verified fixes, Cost · latency · iterations.
- **"What it caught":** har finding ek card me:
  - severity, category, aur `file:line`, jo GitHub pe usi commit ki usi line pe khulta hai
  - title, description, suggested fix
  - model ki confidence (bar ke saath)
  - judge ka verdict (**Valid** / **False positive**) aur uska reason
- **"Where the time went":** fetch, analyze, fix, verify aur publish me kitna time laga.

### 3. Benchmark page: `/benchmark`
Golden dataset ka result. Isme 6 files me jaan-boojh kar bug daale gaye hain aur 2 files bilkul clean hain.
- **Tiles:** Recall (kitne planted bugs pakde), False positive rate, Cases, Run cost. Recall tile me pichle runs ka trend bhi dikhta hai.
- **Per case:** har case expand hota hai:
  - har planted bug, **Caught** ya **Missed** ke saath
  - reviewer ne jo report kiya, har finding **Expected**, **Valid extra** ya **False positive** ke saath
  - iterations, tool calls aur cost
- **Run history:** har run ka recall, false positive rate, aur 70% recall gate pass hua ya fail.
- Main dashboard pe "Benchmark recall" ka ek tile hai jo is page pe le jaata hai. Header me bhi "Benchmark" link hai.

---

## Backend changes

| Kya | Kahan |
|---|---|
| `review_issues` me naye columns: `line_start`, `description`, `suggestion`. Pehle sirf title save hota tha. Purane rows me ye NULL rahenge | `service/schema.sql`, `service/jobs.py`, `service/reviews_repo.py` |
| Nayi table `eval_runs`: har benchmark run ka recall, FP rate, aur har case ki poori detail (JSONB) | `service/schema.sql` |
| History API me har review ke `eval_judged` / `eval_valid` | `reviews_repo.get_review_history` |
| `GET /api/reviews/{id}`: review, saari findings, aur judge ke verdicts. Judge ke titles ko findings se case aur spacing ignore karke match kiya jaata hai | `service/reviews_router.py` |
| `GET /api/eval/offline`: benchmark runs. Sabse naye run me per-case detail hoti hai | `service/eval_router.py` (naya) |
| `run_offline_eval --save`: run ko DB me save karta hai. Har case me expected bugs aur reported findings ka status hota hai | `eval/run_offline_eval.py` |
| Weekly CI eval `--save` ke saath chalta hai. `EVAL_DATABASE_URL` secret set ho to run save hota hai, warna nahi | `.github/workflows/eval.yml` |
| `eval/backfill_online_eval.py` (naya): purane reviews ka judge chalata hai. Diff GitHub compare API se aata hai, clone ki zaroorat nahi | `eval/` |

## Dashboard pe data kaise aayega (deploy ke baad)

1. **Per-PR accuracy:** worker sirf `ONLINE_EVAL_SAMPLE_RATE` (default 15%) reviews ko judge karta hai.
   - Demo ke liye Railway worker pe `ONLINE_EVAL_SAMPLE_RATE=1.0` set karo. Iska kharcha har review pe ek judge call hai.
   - Purane reviews ke liye: `python -m eval.backfill_online_eval --repo sachin-11/ai-code-reviewer`. Isme `DATABASE_URL` Railway Postgres ka public URL hona chahiye.
   - Purane reviews ki description save nahi hui thi, isliye unke cards me sirf title dikhega aur judge bhi sirf title se grade karega.
2. **Benchmark:**
   - GitHub repo secrets me `EVAL_DATABASE_URL` (Railway Postgres ka public URL) add karo.
   - Phir Actions → "Offline Eval" → Run workflow. Har Monday ka scheduled run bhi save hoga.

## Testing

- **Backend:** 201 tests pass. Naye tests:
  - detail me findings aur verdicts aate hain, judge ke title ka casing alag ho tab bhi match hota hai
  - judge na hua review "not judged" dikhata hai, 0 nahi
  - benchmark runs naye se purane order me aate hain, aur per-case detail sirf sabse naye run me hoti hai
  - `/api/reviews/stats` jaise purane routes `/{id}` route ke peeche nahi chhupte
  - missing review pe 404
- **Dashboard:** `npm run build` aur TypeScript dono clean.
- **Visual check:** local API aur dashboard ko demo data ke saath chalaya, aur headless Chrome se teeno pages ke screenshots dekhe. Demo data baad me local DB se hata diya.

## Interview angle

**Q: Aapko kaise pata ki AI reviewer sahi kaam kar raha hai?**
A: Do tareekon se, aur dono dashboard pe dikhte hain.
- **Offline benchmark:** golden dataset me jaan-boojh kar bug daale hue files hain, aur kuch clean files bhi. Reviewer har file review karta hai, phir ek fixed LLM judge har planted bug ko caught ya missed mark karta hai aur har extra finding ko valid ya false positive. Isse recall aur false positive rate milte hain, aur CI me 70% recall ka gate hai.
- **Online:** asli PRs pe koi ground truth nahi hota. Wahan judge diff padh ke har finding ko valid ya false positive bolta hai. Har PR ki accuracy aur har finding ka reason detail page pe dikhta hai.
- **Insaani signal:** reviewers ke 👎 reactions false positive rate track karte hain.
