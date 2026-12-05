import { afterEach, expect, it, vi } from 'vitest';
import { apiDownload, apiGet, queryClient } from '../src/api';
afterEach(() => vi.unstubAllGlobals());
it('follows local read-only redirect envelopes without posting', async () => {
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce(new Response(JSON.stringify({ redirect: '/review/target' })))
    .mockResolvedValueOnce(
      new Response(JSON.stringify({ page: 'review', title: 'Review', data: {} })),
    );
  vi.stubGlobal('fetch', fetcher);
  expect(await apiGet('/review/target/draft')).toMatchObject({ page: 'review' });
  expect(fetcher.mock.calls[1][0]).toBe('/api/ui/review/target');
  expect(fetcher.mock.calls.every(([, init]) => init.method === undefined)).toBe(true);
});
it('rejects external redirect envelopes and bounds redirect loops', async () => {
  const fetcher = vi.fn(
    async () => new Response(JSON.stringify({ redirect: 'https://example.com/' })),
  );
  vi.stubGlobal('fetch', fetcher);
  await expect(apiGet('/review/target/draft')).rejects.toThrow('could not be reopened');
  fetcher.mockImplementation(
    async () => new Response(JSON.stringify({ redirect: '/review/target/draft' })),
  );
  await expect(apiGet('/review/target/draft')).rejects.toThrow('could not be reopened');
  expect(fetcher).toHaveBeenCalledTimes(7);
});
it('never schedules retries, polling, reconnect or focus refresh; localhost works offline', () => {
  expect(queryClient.getDefaultOptions().queries).toMatchObject({
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchInterval: false,
    networkMode: 'always',
  });
  expect(queryClient.getDefaultOptions().mutations).toMatchObject({
    retry: false,
    networkMode: 'always',
  });
});
it('aborts apiDownload before triggering link.click when shouldProceed returns false', async () => {
  const createObjectURL = vi.fn(() => 'blob:stale');
  const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  vi.stubGlobal('URL', { ...URL, createObjectURL });
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/ui/bootstrap') {
        return Response.json({ csrf: 'csrf-token' });
      }
      return new Response('exported', {
        status: 200,
        headers: { 'Content-Disposition': 'attachment; filename="work-record.html"' },
      });
    }),
  );
  await expect(
    apiDownload('/projects/p1/work-record/export', { format: 'html' }, undefined, () => false),
  ).rejects.toMatchObject({ name: 'AbortError' });
  expect(createObjectURL).not.toHaveBeenCalled();
  expect(clickSpy).not.toHaveBeenCalled();
  clickSpy.mockRestore();
});
