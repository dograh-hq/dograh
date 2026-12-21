import { afterEach, describe, expect, it, vi } from 'vitest';

import { uploadToStorage } from './directUpload';

const file = new File(['name'], 'list.csv', { type: 'text/csv' });
const form = {
  upload_url: 'https://storage.test/bucket/',
  upload_fields: {
    key: 'campaigns/7/list.csv',
    'Content-Type': 'text/csv',
    policy: 'signed',
    'x-amz-security-token': 'temporary',
    'x-amz-signature': 'signature',
  },
};

describe('uploadToStorage', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('submits every signed field unchanged with the file last', async () => {
    const post = vi.fn().mockResolvedValue({ ok: true });
    vi.stubGlobal('fetch', post);
    await uploadToStorage(form, file);
    expect(post).toHaveBeenCalledTimes(1);
    const [url, options] = post.mock.calls[0];
    expect(url).toBe(form.upload_url);
    expect(options.method).toBe('POST');
    expect(options.credentials).toBe('omit');
    expect(options.headers).toBeUndefined();
    expect(Array.from(options.body.entries())).toEqual([
      ...Object.entries(form.upload_fields),
      ['file', file],
    ]);
  });

  it('stops on a storage rejection and never retries an unsigned upload', async () => {
    const post = vi.fn().mockResolvedValue({ ok: false, status: 400 });
    vi.stubGlobal('fetch', post);
    await expect(uploadToStorage(form, file)).rejects.toThrow('File upload failed');
    expect(post).toHaveBeenCalledTimes(1);
  });

  it('rejects old responses that omit the policy', async () => {
    const post = vi.fn();
    vi.stubGlobal('fetch', post);
    await expect(uploadToStorage({ ...form, upload_fields: {} }, file)).rejects.toThrow('Missing signed');
    expect(post).not.toHaveBeenCalled();
  });
});
