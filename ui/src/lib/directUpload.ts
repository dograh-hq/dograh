// Client-side feedback only. The signed storage policy enforces these limits.
export const MAX_UPLOAD_BYTES = {
  document: 5 * 1024 * 1024,
  recording: 5 * 1024 * 1024,
  campaignCsv: 10 * 1024 * 1024,
  ambientNoise: 10 * 1024 * 1024,
} as const;

interface UploadForm {
  upload_url: string;
  upload_fields: Record<string, string>;
}

export async function uploadToStorage(form: UploadForm, file: File): Promise<void> {
  if (!form.upload_fields?.policy || !form.upload_fields.key) {
    throw new Error('Missing signed upload form. Refresh and retry.');
  }
  const body = new FormData();
  for (const [name, value] of Object.entries(form.upload_fields)) {
    body.append(name, value);
  }
  // S3 requires the file last. The browser supplies the multipart boundary.
  body.append('file', file);
  const response = await fetch(form.upload_url, {
    method: 'POST',
    body,
    credentials: 'omit',
    redirect: 'error',
  });
  if (!response.ok) {
    throw new Error('File upload failed for ' + file.name);
  }
}
