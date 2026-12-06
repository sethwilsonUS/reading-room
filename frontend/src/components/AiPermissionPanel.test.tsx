import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { pageKey, type Fields, type UiPage } from '../api';
import { AiPermissionPanel } from './AiPermissionPanel';

function renderPanel(
  props: {
    entityId?: string;
    actionPath?: string;
    permission: Record<string, unknown>;
    headingLevel?: 'h2' | 'h3';
  },
  post?: (fields: Fields) => Response,
) {
  const requests: { path: string; fields: Fields }[] = [];
  const entityId = props.entityId ?? 'work_1';
  const actionPath = props.actionPath ?? '/books/work_1/ai-permission';
  const path = `/books/${entityId}`;
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
      if (init?.method === 'POST') {
        const fields = (JSON.parse(String(init.body)) as { fields: Fields }).fields;
        requests.push({ path: String(input), fields });
        return (
          post?.(fields) ??
          Response.json({
            page: 'book',
            title: 'Synthetic Book',
            nav: 'books',
            data: {
              work: { id: entityId, title: 'Synthetic Book', author: 'Jane Doe' },
              section_offset: 0,
              outline: null,
              ai_permission: {
                permission: fields.permission,
                permission_label:
                  fields.permission === 'local_only' ? 'Local only' : 'External AI allowed',
                is_local_only: fields.permission === 'local_only',
                allows_external_ai: fields.permission === 'external_allowed',
                origin: fields.origin,
                origin_label:
                  fields.origin === 'institutional_license'
                    ? 'Institutional or library license'
                    : 'User choice',
                reason: fields.reason,
                recorded: true,
                version: Number(fields.version ?? 0) + 1,
              },
              semantic_coverage: null,
              message: '',
              error: '',
              permission_message:
                fields.permission === 'local_only'
                  ? 'AI processing permission saved as Local only.'
                  : 'AI processing permission saved as External AI allowed. No paid processing was started automatically.',
              permission_error: '',
              refresh_failed: false,
            },
          } satisfies UiPage)
        );
      }
      return Response.json({});
    }),
  );

  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity }, mutations: { retry: false } },
  });
  client.setQueryData(pageKey(path), {
    page: 'book',
    title: 'Synthetic Book',
    nav: 'books',
    data: {
      work: { id: entityId, title: 'Synthetic Book', author: 'Jane Doe' },
      section_offset: 0,
      outline: null,
      ai_permission: props.permission,
      semantic_coverage: null,
      message: '',
      error: '',
      permission_message: '',
      permission_error: '',
      refresh_failed: false,
    },
  } satisfies UiPage);

  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <AiPermissionPanel
          entityId={entityId}
          actionPath={actionPath}
          permission={props.permission}
          headingLevel={props.headingLevel}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );

  return { requests, client, ...view };
}

afterEach(() => vi.unstubAllGlobals());

describe('AiPermissionPanel', () => {
  it('mounts live regions permanently before interaction and saves a local-only restriction', async () => {
    const user = userEvent.setup();
    const { requests } = renderPanel({
      permission: {
        permission: 'external_allowed',
        permission_label: 'External AI allowed',
        is_local_only: false,
        origin: 'default',
        origin_label: 'Library default (unrestricted source)',
        reason: 'No source-specific restriction recorded.',
        recorded: false,
        version: 0,
      },
    });

    // Live regions exist before any user interaction so screen readers announce updates reliably.
    expect(screen.getByRole('status')).toHaveTextContent('');
    expect(screen.getByRole('alert')).toHaveTextContent('');
    expect(screen.getByText('External AI allowed')).toBeVisible();

    await user.click(screen.getByRole('button', { name: 'Change AI processing permission' }));
    expect(screen.getByRole('radio', { name: /External AI allowed/i })).toHaveFocus();
    await user.click(screen.getByRole('radio', { name: /Local only/i }));
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();

    await user.selectOptions(screen.getByLabelText('Origin'), 'institutional_license');
    await user.type(screen.getByLabelText('Reason'), 'Licensed library e-resource');
    await user.click(screen.getByRole('button', { name: 'Save AI processing permission' }));

    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0]).toEqual({
      path: '/api/ui/books/work_1/ai-permission',
      fields: {
        version: '0',
        permission: 'local_only',
        origin: 'institutional_license',
        reason: 'Licensed library e-resource',
        confirm_less_restrictive: '',
      },
    });
    expect(screen.getByRole('status')).toHaveTextContent('saved as Local only');
  });

  it('requires explicit confirmation before changing from Local only to External AI allowed', async () => {
    const user = userEvent.setup();
    const { requests } = renderPanel({
      permission: {
        permission: 'local_only',
        permission_label: 'Local only',
        is_local_only: true,
        origin: 'institutional_license',
        origin_label: 'Institutional or library license',
        reason: 'Licensed library e-resource.',
        recorded: true,
        version: 2,
      },
    });

    await user.click(screen.getByRole('button', { name: 'Change AI processing permission' }));
    expect(screen.getByRole('radio', { name: /Local only/i })).toHaveFocus();
    await user.click(screen.getByRole('radio', { name: /External AI allowed/i }));

    const confirmBox = screen.getByRole('checkbox', {
      name: /I confirm this source’s license or terms allow external AI processing/i,
    });
    expect(confirmBox).not.toBeChecked();

    // Attempting to submit without confirmation shows an alert, focuses the checkbox, and sends no request.
    await user.click(screen.getByRole('button', { name: 'Confirm and allow external AI' }));
    expect(screen.getByRole('alert')).toHaveTextContent(/Confirm that this source/i);
    expect(confirmBox).toHaveFocus();
    expect(requests).toHaveLength(0);

    // Switching back to Local only and returning resets confirmation state cleanly.
    await user.click(confirmBox);
    expect(confirmBox).toBeChecked();
    await user.click(screen.getByRole('radio', { name: /Local only/i }));
    await user.click(screen.getByRole('radio', { name: /External AI allowed/i }));
    expect(
      screen.getByRole('checkbox', {
        name: /I confirm this source’s license or terms allow external AI processing/i,
      }),
    ).not.toBeChecked();

    await user.click(
      screen.getByRole('checkbox', {
        name: /I confirm this source’s license or terms allow external AI processing/i,
      }),
    );
    await user.clear(screen.getByLabelText('Reason'));
    await user.type(screen.getByLabelText('Reason'), 'Replaced with personal DRM-free copy.');
    await user.click(screen.getByRole('button', { name: 'Confirm and allow external AI' }));

    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].fields.confirm_less_restrictive).toBe('yes');
    expect(requests[0].fields.permission).toBe('external_allowed');
    expect(screen.getByRole('status')).toHaveTextContent('External AI allowed');
  });

  it('rejects empty reason with alert focus and resets state when entityId changes', async () => {
    const user = userEvent.setup();
    const perm = {
      permission: 'external_allowed',
      permission_label: 'External AI allowed',
      is_local_only: false,
      origin: 'default',
      origin_label: 'Library default (unrestricted source)',
      reason: 'Default',
      recorded: false,
      version: 0,
    };
    const { rerender, client } = renderPanel({ entityId: 'work_1', permission: perm });

    await user.click(screen.getByRole('button', { name: 'Change AI processing permission' }));
    await user.click(screen.getByRole('button', { name: 'Save AI processing permission' }));
    expect(screen.getByRole('alert')).toHaveTextContent(/Provide a brief reason/i);
    expect(screen.getByLabelText('Reason')).toHaveFocus();

    rerender(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={['/books/work_2']}>
          <AiPermissionPanel
            entityId="work_2"
            actionPath="/books/work_2/ai-permission"
            permission={perm}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.queryByLabelText('Reason')).not.toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('');
  });

  it('preserves keyboard focus on the submit button when a server error occurs', async () => {
    const user = userEvent.setup();
    renderPanel(
      {
        permission: {
          permission: 'external_allowed',
          permission_label: 'External AI allowed',
          is_local_only: false,
          origin: 'default',
          origin_label: 'Library default (unrestricted source)',
          reason: 'Default',
          recorded: false,
          version: 0,
        },
      },
      () =>
        Response.json(
          { error: 'Permission changed in another view. Refresh and try again.' },
          { status: 409 },
        ),
    );

    await user.click(screen.getByRole('button', { name: 'Change AI processing permission' }));
    expect(screen.getByRole('radio', { name: /External AI allowed/i })).toHaveFocus();
    await user.click(screen.getByRole('radio', { name: /Local only/i }));
    await user.type(screen.getByLabelText('Reason'), 'Licensed library e-resource.');
    const saveButton = screen.getByRole('button', { name: 'Save AI processing permission' });
    await user.click(saveButton);

    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent(/Permission changed in another view/i),
    );
    expect(saveButton).toHaveFocus();
    expect(screen.getByLabelText('Reason')).toHaveValue('Licensed library e-resource.');
  });

  it('aborts in-flight save request on entity switch or unmount and re-announces repeated validation errors', async () => {
    const user = userEvent.setup();
    const perm = {
      permission: 'external_allowed',
      permission_label: 'External AI allowed',
      is_local_only: false,
      origin: 'default',
      origin_label: 'Library default (unrestricted source)',
      reason: 'Default',
      recorded: false,
      version: 0,
    };

    const signals: AbortSignal[] = [];
    const releaseRef: { current: (() => void) | null } = { current: null };
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input) === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
        if (init?.method === 'POST') {
          if (init.signal) signals.push(init.signal);
          await new Promise<void>((resolve) => {
            releaseRef.current = resolve;
          });
          return Response.json({ error: 'late response' }, { status: 500 });
        }
        return Response.json({});
      }),
    );

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { rerender, unmount } = render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={['/books/work_1']}>
          <AiPermissionPanel
            entityId="work_1"
            actionPath="/books/work_1/ai-permission"
            permission={perm}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await user.click(screen.getByRole('button', { name: 'Change AI processing permission' }));
    // Submit empty reason twice in a row to verify repeated error re-announces cleanly.
    await user.click(screen.getByRole('button', { name: 'Save AI processing permission' }));
    expect(screen.getByRole('alert')).toHaveTextContent(/Provide a brief reason/i);
    await user.click(screen.getByRole('button', { name: 'Save AI processing permission' }));
    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent(/Provide a brief reason/i),
    );

    // Start an in-flight POST, then switch entityId and verify AbortSignal fired.
    await user.type(screen.getByLabelText('Reason'), 'Licensed copy.');
    await user.click(screen.getByRole('button', { name: 'Save AI processing permission' }));
    await waitFor(() => expect(signals).toHaveLength(1));
    expect(signals[0].aborted).toBe(false);

    rerender(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={['/books/work_2']}>
          <AiPermissionPanel
            entityId="work_2"
            actionPath="/books/work_2/ai-permission"
            permission={perm}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(signals[0].aborted).toBe(true);
    releaseRef.current?.();
    unmount();
  });

  it('merges only permission fields into cached book data when refresh_failed is true', async () => {
    const user = userEvent.setup();
    const initialSections = [{ id: 'sec_1', title: 'Chapter One', passage_id: 'p_1' }];
    const { client } = renderPanel(
      {
        permission: {
          permission: 'external_allowed',
          permission_label: 'External AI allowed',
          is_local_only: false,
          origin: 'default',
          origin_label: 'Library default (unrestricted source)',
          reason: 'No restriction recorded.',
          recorded: false,
          version: 0,
        },
      },
      (fields) =>
        Response.json({
          page: 'book',
          title: 'work_1',
          nav: 'books',
          data: {
            work: { id: 'work_1', title: 'work_1', author: '', sections: [] },
            section_offset: 0,
            outline: null,
            ai_permission: {
              permission: fields.permission,
              permission_label: 'Local only',
              is_local_only: true,
              allows_external_ai: false,
              origin: fields.origin,
              origin_label: 'Institutional or library license',
              reason: fields.reason,
              recorded: true,
              version: 1,
            },
            semantic_coverage: null,
            message: '',
            error: '',
            permission_message:
              'AI processing permission saved as Local only. The page could not refresh every detail; reload before making another change.',
            permission_error: '',
            refresh_failed: true,
          },
        } satisfies UiPage),
    );
    client.setQueryData(pageKey('/books/work_1'), {
      page: 'book',
      title: 'Preserved Synthetic Book',
      nav: 'books',
      data: {
        work: {
          id: 'work_1',
          title: 'Preserved Synthetic Book',
          author: 'Jane Doe',
          sections: initialSections,
          semantic_coverage: { engine: 'openai', state: 'ready' },
        },
        section_offset: 0,
        outline: null,
        ai_permission: {
          permission: 'external_allowed',
          is_local_only: false,
          version: 0,
        },
        semantic_coverage: { engine: 'openai', state: 'ready' },
        message: '',
        error: '',
        permission_message: '',
        permission_error: '',
        refresh_failed: false,
      },
    } satisfies UiPage);

    await user.click(screen.getByRole('button', { name: 'Change AI processing permission' }));
    await user.click(screen.getByRole('radio', { name: /Local only/i }));
    await user.type(screen.getByLabelText('Reason'), 'Licensed library e-resource.');
    await user.click(screen.getByRole('button', { name: 'Save AI processing permission' }));

    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(/could not refresh every detail/i),
    );
    const cached = client.getQueryData<UiPage>(pageKey('/books/work_1'));
    expect(cached?.page).toBe('book');
    if (cached && cached.page === 'book') {
      expect(cached.title).toBe('Preserved Synthetic Book');
      expect(cached.data.work.title).toBe('Preserved Synthetic Book');
      expect(cached.data.work.author).toBe('Jane Doe');
      expect(cached.data.work.sections).toEqual(initialSections);
      expect(cached.data.ai_permission?.permission).toBe('local_only');
      expect(cached.data.semantic_coverage).toBeNull();
      expect(cached.data.refresh_failed).toBe(true);
    }
  });

  it('fails closed when permission is missing or unrecognized and requires confirmation to allow external AI', async () => {
    const user = userEvent.setup();
    const { requests } = renderPanel({
      permission: {},
    });

    expect(screen.getByText('Local only (unverified)')).toBeVisible();
    expect(screen.getByText(/treating this source as local-only/i)).toBeVisible();

    await user.click(screen.getByRole('button', { name: 'Change AI processing permission' }));
    expect(screen.getByRole('radio', { name: /Local only/i })).toBeChecked();

    await user.click(screen.getByRole('radio', { name: /External AI allowed/i }));
    const confirmBox = screen.getByRole('checkbox', {
      name: /I confirm this source’s license or terms allow external AI processing/i,
    });
    expect(confirmBox).not.toBeChecked();

    await user.type(screen.getByLabelText('Reason'), 'Verified personal copy.');
    await user.click(screen.getByRole('button', { name: 'Confirm and allow external AI' }));
    expect(screen.getByRole('alert')).toHaveTextContent(/Confirm that this source/i);
    expect(requests).toHaveLength(0);
  });

  it('submits the permission version captured when the editor opened even after a concurrent prop update', async () => {
    const user = userEvent.setup();
    const { rerender, client, requests } = renderPanel({
      permission: {
        permission: 'external_allowed',
        permission_label: 'External AI allowed',
        is_local_only: false,
        allows_external_ai: true,
        origin: 'user_choice',
        origin_label: 'User choice',
        reason: 'Initial open state.',
        recorded: true,
        version: 1,
      },
    });

    await user.click(screen.getByRole('button', { name: 'Change AI processing permission' }));
    await user.clear(screen.getByLabelText('Reason'));
    await user.type(screen.getByLabelText('Reason'), 'Keep draft targeting version 1.');

    // Simulate a background refetch updating the prop to version 2 while the editor stays open.
    rerender(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={['/books/work_1']}>
          <AiPermissionPanel
            entityId="work_1"
            actionPath="/books/work_1/ai-permission"
            permission={{
              permission: 'local_only',
              permission_label: 'Local only',
              is_local_only: true,
              allows_external_ai: false,
              origin: 'institutional_license',
              origin_label: 'Institutional or library license',
              reason: 'Concurrent restriction to version 2.',
              recorded: true,
              version: 2,
            }}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await user.click(
      screen.getByRole('checkbox', {
        name: /I confirm this source’s license or terms allow external AI processing/i,
      }),
    );
    await user.click(screen.getByRole('button', { name: 'Confirm and allow external AI' }));

    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].fields.version).toBe('1');
  });

  it('announces both save notice and separate reconciliation warning when returned on 200 OK', async () => {
    const user = userEvent.setup();
    renderPanel(
      {
        permission: {
          permission: 'external_allowed',
          permission_label: 'External AI allowed',
          is_local_only: false,
          allows_external_ai: true,
          origin: 'default',
          origin_label: 'Library default (unrestricted source)',
          reason: '',
          recorded: false,
          version: 0,
        },
      },
      (fields) =>
        Response.json({
          page: 'book',
          title: 'Synthetic Book',
          nav: 'books',
          data: {
            work: { id: 'work_1', title: 'Synthetic Book', author: '', sections: [] },
            section_offset: 0,
            outline: null,
            ai_permission: {
              permission: fields.permission,
              permission_label: 'Local only',
              is_local_only: true,
              allows_external_ai: false,
              origin: fields.origin,
              origin_label: 'User choice',
              reason: fields.reason,
              recorded: true,
              version: 1,
            },
            semantic_coverage: null,
            message: '',
            error: '',
            permission_message: 'AI processing permission saved as Local only.',
            permission_error: 'Linked intake jobs could not all be updated immediately.',
            refresh_failed: false,
          },
        } satisfies UiPage),
    );

    await user.click(screen.getByRole('button', { name: 'Change AI processing permission' }));
    await user.click(screen.getByRole('radio', { name: /Local only/i }));
    await user.type(screen.getByLabelText('Reason'), 'Restrict locally.');
    await user.click(screen.getByRole('button', { name: 'Save AI processing permission' }));

    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(/saved as Local only/i),
    );
    expect(screen.getByRole('alert')).toHaveTextContent(
      /Linked intake jobs could not all be updated immediately/i,
    );
  });
});
