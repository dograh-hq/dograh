## Knowledge and recordings

- `list_documents` returns the organisation's knowledge-base documents with
  their `processing_status`. A completed document is ready. A new one that is
  still pending or processing cannot answer yet. One being indexed again after
  an edit keeps answering from its last good text, so it is still usable. A
  failed one has to be fixed first. The list is metadata; it does not contain
  the document text.
- `list_recordings` returns the organisation's recorded audio.
- Documents and recordings are uploaded by the user in the product. You cannot
  upload them. If one is missing, tell the user where to upload it.
