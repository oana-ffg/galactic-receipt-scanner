# Processing a saved batch

For document grouping, deduplication, named multi-page PDFs, handwriting and invoice
checks, use the project [receipt-processing skill](agent-skills/skills/receipt-processing/SKILL.md).
The owner-only **Review receipts** tab at `/review` shows Ready, Needs review, Broken and
Duplicate records, with source images, editable decisions and history. The instructions
below describe the underlying capture/OCR artifacts; document processing adds a separate
versioned layer and never rewrites scan timestamps or source metadata.

This workflow belongs to the owner's Work/Codex session after scanning. The operator
does not need to sort receipts, transcribe text or create PDFs while feeding the camera.

1. Open the private dashboard as the owner. Use `list_receipts` and follow every `next`
   cursor for current takes, including captures marked `manual-review`. Record `receipt_id`, capture ID, take number, source
   SHA-256 and output status. Count each `receipt_id` once. Also list with `history: true`
   to reconcile all previous, forced and rejected takes. Accepted takes are preferred over
   forced retakes. `is_current` identifies the selected take for each receipt; `current_capture_id` links history to it. A receipt with no accepted
   take stays on the review list. Recheck current selection before final reporting.
   Older captures without recorded retake links need visual duplicate review; do not
   infer receipt identity from matching amounts or nearby capture times.
2. Inspect `manual-review` originals directly and keep them on the review list until
   their content is established from the pixels. They are excluded from automatic OCR
   and cropping; use source-backed visual transcription and the versioned artifact API
   for any manually prepared outputs. Do not discard a forced take because an earlier
   accepted take is still current.
3. Run the Luna workflow through the receipt-processing skill. Luna first reads the
   document pixels and freezes the page layout. The processing worker then runs PP-OCR
   on those crops and rotations outside the browser, saves immutable OCR artifacts,
   and returns the text to the same Luna worker for reassessment.
4. Retrieve and visually inspect each original. Compare its text, amounts and merchant
   heading with the saved Luna and PP readings. PP text polygons, confidence and source
   provenance remain available in the review comparison and optional OCR overlay.
   Confidence scores do not prove correctness.
5. Review Danish characters, decimal commas, minus signs, discounts, dates, VAT and totals
   against the pixels. Do not infer a missing digit from arithmetic. For pictorial logos,
   describe what is visible; do not invent a merchant identity. A leaf or other graphic
   misread as a character is a visual-review finding, not a transaction value.
6. Save the source-backed transcription with `save_receipt_transcription`. Include
   provenance, explicit uncertainties, and regions `{kind, text, box, uncertain}`.
   `box` is `[left, top, right, bottom]` in original pixels; `kind` is `text`, `logo`
   `handwriting` or `unreadable`. Use null text where it cannot be read. Originals and earlier OCR
   versions remain intact. Transcription remains unverified for accounting purposes.
7. Use `prepare_receipt_outputs` for crops and image PDFs only when wanted. Failures
   leave the original intact. Reconcile the final manifest against all captured IDs:
   completed, rejected or explicitly unresolved. Report every unresolved source.

The browser only displays saved OCR; it does not run transcription. The Luna processing
worker produces the searchable PDF using PP's saved search layer. Browser PDF generation
can reuse matching saved OCR but never starts recognition when it is missing. Resume
interrupted processing from saved output status and the manifest.

Recent captures shows the original with its saved outline beside an unsaved PDF draft.
Visible rows are processed one at a time on the desktop, after checking the original's
hash. The draft reruns current checks and uses a rotated crop around the detected paper;
it does not stretch folded corners into a rectangle or flatten physical creases.
The preview shows a thumbnail of the exact image embedded in its downloadable PDF.
Drafts do not change saved artifacts, capture status or which retake is current. A failed
check leaves the original available with an explanation. Review the output before using
`prepare_receipt_outputs` to persist a derivative; old saved PDFs remain separate.
