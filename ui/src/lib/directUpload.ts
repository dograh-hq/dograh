import { MAX_UPLOAD_BYTES } from '@/client/uploadLimits.gen';

export { MAX_UPLOAD_BYTES };

export function uploadLimitLabel(kind: keyof typeof MAX_UPLOAD_BYTES): string {
  return String(MAX_UPLOAD_BYTES[kind] / (1024 * 1024)) + ' MiB';
}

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
    throw new Error(`File upload failed for ${file.name} (HTTP ${response.status})`);
  }
}
