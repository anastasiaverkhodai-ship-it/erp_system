# Primary sources and explicit unresolved interpretations

Prepared2026-12-08. Scope: legal entities except FOP/independent professionals, monthly J0510411, first original monthJuly2026. Other form families/earlier reporting periods are not silently treated as equivalent.

The retained Rada primary text is `docs/normative_evidence/2026_11_28_completion/official_sources/order4_print.html`, SHA256 `89f6b9ce5db9c52751c4a47cff7b609735abe4201eabfc35989e1d05f88c1229`, with its existing paragraphs JSON. Current edition: Order24307.05.2026 and Order28427.05.2026. The Ministry index accidentally displays26.05 for284, while the actual signed PDF says27.05; use the signed document.

[Ministry2026 orders index](https://mof.gov.ua/uk/orders_of_the_Ministry_of_Finance_of_Ukraine_in_2026.) links the signed243/284 instruments and legal-entity main/D1/4DF/D5/D6 forms. These primary documents establish the amended form edition; the index has no separate current Appendix2 download visible in the inspected entry.

[Current DPS explanation,29.09.2026](https://zak.tax.gov.ua/media-ark/news-ark/1054572.html) confirms first legal-entity reportJuly2026 filedfrom01.08.2026 and the current correction method: only affected annexes/rows, full previous row plus marker1 for exclusion, full corrected row plus marker0 for insertion. Actual accepted-report lineage is required; an internal packet cannot supply it. Current form applies at correction submission, so this patch does not attempt earlier-year correction transformations.

Retained Order4 legal-entity anchors used by the implementation:

| Cell/rule | Exact anchor | Meaning |
|---|---|---|
| Employment counts | n1763,n1764 | People with corresponding income category, not number of contracts or extra PSP rows |
| Gross accrued | n1769–n1771 | Monthly earned gross independently of payment, including withholding/PSP rather than net |
| Gross paid | n1772,n1773 | Separate actual payment and timely next-month salary attribution |
| PIT | n1774,n1775 | Accrued versus remitted tax require their own period evidence |
| Military levy | n1776,n1777 | Accrued versus remitted likewise |
| Money format | n1778 | UAH/cents |
| Income code | n1779,n1780 | Classification preserved for later debt payment; special per-contract categories need separate implementation |
| Hiring/dismissal | n1781–n1786 | Actual employment events, including prior dismissal with current payment |
| PSP code | n1787,n1788 | Appendix2 code and actual month entitlement; no code inferred just from a raw amount |
| Marker | n1789 | Only new/correction,0insert1exclude |
| Physical totals | n1790 | Reported column totals; separate economic delta is retained in correction reconciliation |

Current n1780 no longer gives a clear explicit combined-PSP multiple-row instruction. It cannot alone justify copying the old ZIR layout as approved. n1788 itself has a graph8/graph9 inconsistency in the no-benefit dash sentence; this patch does not invent an authoritative correction to the text.

Current Appendix2 is linked from retained Rada text as [f438431n2135.docx](https://zakon.rada.gov.ua/laws/file/text/138/f438431n2135.docx). Retrieval failed: web tool could not open it; ordinary read-only download receivedHTTP405. No challenge bypass and no substitute document fabricated. The current directory01–04 has not been upgraded to verified based on a secondary copy.

[Official earlier Appendix2 PDF](https://tax.gov.ua/data/normativ/000/001/63719/11_dodatok_2_do_Poryadku_dov_dnik_oznak_dohodu_24_01_2024.pdf#page=58) supports the historical candidate meaning of01basic,02enhanced150%,03enhanced200%,04two-or-more children. It does NOT prove the current243 edition by itself. Its dates/filename are retained as observed, not relabelled2026.

[Old ZIR42644](https://zir.tax.gov.ua/main/bz/view/?id=42644&src=ques) supplies historical technical rationale for02/04 rows with financial sums only once; the page explicitly marks the answer inactive after use of the new243 form. This patch therefore names its output additional_relief_candidate and keeps CURRENT_02_04_MULTIPLE_ROW_LAYOUT_VERIFICATION unresolved. ZIR37066 and old2025 regional explanations were not treated as current approval.

No new source establishes independent reviewer identity, approval, authentic R12-H issuer/withholding evidence, or company-specific documents. None are invented by this implementation.
