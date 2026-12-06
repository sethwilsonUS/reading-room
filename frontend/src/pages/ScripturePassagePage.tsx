import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import {
  apiScripturePassage,
  usePage,
  type ScriptureLocatorData,
  type ScriptureMatchData,
  type ScripturePassageData,
} from '../api';
import { BookshareReaderLink } from '../components/BookshareReaderLink';
import { object, records, safeBookshareReaderHref, safeHref, text } from '../data';
import { PageState } from '../ui';

const DEFAULT_TEXT_TYPES: ReadonlyArray<{ value: string; label: string }> = [
  { value: 'scripture', label: 'Scripture' },
  { value: 'commentary', label: 'Commentary' },
  { value: 'poetry', label: 'Poetry' },
  { value: 'quotation', label: 'Quotation' },
  { value: 'caption', label: 'Caption' },
  { value: 'translation_note', label: 'Translation note' },
  { value: 'editorial', label: 'Editorial' },
  { value: 'index', label: 'Index' },
  { value: 'reference', label: 'Reference' },
  { value: 'prose', label: 'Prose' },
  { value: 'mixed', label: 'Mixed' },
  { value: 'unknown', label: 'Unknown' },
];

const RESOLUTION_KIND_OPTIONS: ReadonlyArray<{ value: string; label: string }> = [
  { value: 'all', label: 'All references (explicit & inferred)' },
  { value: 'explicit', label: 'Explicit references only' },
  { value: 'inferred', label: 'Contextual (inferred) only' },
];

interface ScriptureFilterParams {
  ref: string;
  book: string;
  workId: string;
  textType: string;
  resolutionKind: string;
  sourceKind: string;
}

function readParamsFromSearch(search: string): ScriptureFilterParams {
  const params = new URLSearchParams(search);
  const rawRes = (params.get('resolution_kind') ?? '').trim();
  return {
    ref: params.get('ref') ?? '',
    book: params.get('book') ?? '',
    workId: params.get('work_id') ?? '',
    textType: params.get('text_type') ?? '',
    resolutionKind: rawRes || 'all',
    sourceKind: params.get('source_kind') ?? '',
  };
}

function buildScriptureUrl(fields: ScriptureFilterParams): string {
  const params = new URLSearchParams();
  if (fields.ref.trim()) params.set('ref', fields.ref.trim());
  if (fields.book.trim()) params.set('book', fields.book.trim());
  if (fields.workId.trim()) params.set('work_id', fields.workId.trim());
  if (fields.textType.trim()) params.set('text_type', fields.textType.trim());
  if (fields.resolutionKind && fields.resolutionKind !== 'all') {
    params.set('resolution_kind', fields.resolutionKind);
  }
  if (fields.sourceKind.trim()) params.set('source_kind', fields.sourceKind.trim());
  const qs = params.toString();
  return qs ? `/scripture?${qs}` : '/scripture';
}

function formatLocatorRungLabel(rung: string): string {
  switch (rung) {
    case 'printed_page':
      return 'Printed page';
    case 'standard_reference':
      return 'Standard reference';
    case 'chapter_or_section':
    case 'section':
      return 'Chapter or section';
    case 'unavailable':
      return 'Locator unavailable';
    default:
      return rung.replaceAll('_', ' ');
  }
}

function formatVerificationBadge(locator: ScriptureLocatorData): {
  label: string;
  tone: 'verified' | 'pending' | 'unverified';
} {
  if (locator.rung === 'unavailable') {
    return { label: 'Locator unavailable', tone: 'unverified' };
  }
  if (locator.verified || locator.status === 'verified') {
    return { label: 'Locator verified', tone: 'verified' };
  }
  if (locator.status === 'pending_verification') {
    return { label: 'Locator pending verification', tone: 'pending' };
  }
  return { label: 'Locator unverified', tone: 'unverified' };
}

function safeLocalSpotCheckPath(url: string): string | null {
  if (!url || !url.startsWith('/') || url.startsWith('//')) return null;
  const checked = safeHref(url, '');
  return checked && checked.startsWith('/') && !checked.startsWith('//') ? checked : null;
}

function formatStatusAnnouncement(
  submittedRef: string,
  passageQueryPending: boolean,
  data: ScripturePassageData | undefined,
): string {
  if (!submittedRef) return '';
  if (passageQueryPending) {
    return `Looking up Scripture references for ${submittedRef}…`;
  }
  if (!data) return '';
  const refLabel = data.query.normalized_ref || data.query.raw_text || submittedRef;
  if (data.total_matches === 0) {
    return `No indexed Scripture references matched ${refLabel}.`;
  }
  return (
    `Found ${data.total_matches} matching Scripture ${data.total_matches === 1 ? 'reference' : 'references'} ` +
    `across ${data.total_books} ${data.total_books === 1 ? 'book' : 'books'} for ${refLabel} ` +
    `(${data.explicit_matches} explicit, ${data.inferred_matches} inferred).`
  );
}

function MatchCard({ match, bookTitle }: { match: ScriptureMatchData; bookTitle: string }) {
  const isInferred = match.resolution_kind === 'inferred';
  const verBadge = formatVerificationBadge(match.locator);
  const rungLabel = formatLocatorRungLabel(match.locator.rung);
  const locDisplay = match.locator.display || match.locator.value || 'Locator unavailable';
  const spotCheckUrl = safeLocalSpotCheckPath(match.spot_check_url);
  const hasBookshare = Boolean(safeBookshareReaderHref(match.bookshare_reader_url));
  const provenanceHeading = match.inferred_from_heading?.trim() ?? '';
  const provenanceRef = match.inferred_from_ref?.trim() ?? '';

  return (
    <li className="scripture-match-item">
      <article className="scripture-match-card">
        <div className="scripture-match-header">
          <p className="scripture-match-ref">
            <strong>{match.normalized_ref}</strong>
            {match.open_ended ? ' (open-ended)' : ''}
            <span className="scripture-source-kind">
              {' '}
              · {match.source_kind === 'heading' ? 'Heading' : 'Paragraph'}
            </span>
          </p>
          <div className="scripture-match-badges">
            <span
              className={`scripture-badge ${
                isInferred ? 'scripture-badge-inferred' : 'scripture-badge-explicit'
              }`}
            >
              {isInferred ? 'Inferred from context' : 'Explicit reference'}
            </span>
            <span className={`scripture-badge scripture-badge-verify-${verBadge.tone}`}>
              {verBadge.label}
            </span>
          </div>
        </div>

        <p className="scripture-raw-snippet">
          <span className="label">Matched text:</span> “{match.raw_text}”
        </p>

        {isInferred && (
          <p className="scripture-provenance">
            <strong>Context provenance:</strong>{' '}
            {provenanceRef ? `Inferred from ${provenanceRef}` : 'Inferred from preceding context'}
            {provenanceHeading ? ` under heading “${provenanceHeading}”` : ''}
          </p>
        )}

        {match.section_title && (
          <p className="hint scripture-section-line">
            <strong>Section:</strong> {match.section_title}
          </p>
        )}

        <p className="scripture-locator-line">
          <strong>Citation locator ({rungLabel}):</strong> {locDisplay}
          {match.locator.origin_label ? ` · ${match.locator.origin_label}` : ''}
        </p>

        {(spotCheckUrl || hasBookshare) && (
          <div className="scripture-match-actions">
            {spotCheckUrl && (
              <Link className="text-link" to={spotCheckUrl}>
                Spot-check in Reading Room <span aria-hidden="true">→</span>
              </Link>
            )}
            {hasBookshare && (
              <BookshareReaderLink
                url={match.bookshare_reader_url}
                destinationCue={[bookTitle, match.section_title, match.normalized_ref]
                  .filter(Boolean)
                  .join(', ')}
                variant="inline"
              />
            )}
          </div>
        )}
      </article>
    </li>
  );
}

export function ScripturePassagePage() {
  const location = useLocation();
  const navigate = useNavigate();
  const pageQuery = usePage('/scripture');

  const urlParams = readParamsFromSearch(location.search);
  const submittedRef = urlParams.ref.trim();

  const [draft, setDraft] = useState<ScriptureFilterParams>(urlParams);
  const [clientError, setClientError] = useState('');
  const refInputRef = useRef<HTMLInputElement | null>(null);
  const pendingPreserveDraftRef = useRef<string | null>(null);
  const refInputId = useId();
  const refHelpId = useId();
  const resolutionId = useId();
  const textTypeId = useId();
  const bookFilterId = useId();

  useEffect(() => {
    const parsed = readParamsFromSearch(location.search);
    const preserveDraft = pendingPreserveDraftRef.current === location.search;
    pendingPreserveDraftRef.current = null;
    setDraft((prev) =>
      preserveDraft
        ? {
            ...parsed,
            ref: prev.ref,
            book: prev.book,
          }
        : parsed,
    );
    setClientError('');
  }, [location.search]);

  const passageQuery = useQuery({
    queryKey: [
      'scripture-passage',
      submittedRef,
      urlParams.book.trim(),
      urlParams.workId.trim(),
      urlParams.textType.trim(),
      urlParams.resolutionKind,
      urlParams.sourceKind.trim(),
    ],
    enabled: Boolean(submittedRef),
    queryFn: ({ signal }) =>
      apiScripturePassage(
        {
          ref: submittedRef,
          book: urlParams.book.trim() || undefined,
          work_id: urlParams.workId.trim() || undefined,
          text_type: urlParams.textType.trim() || undefined,
          resolution_kind: urlParams.resolutionKind || 'all',
          source_kind: urlParams.sourceKind.trim() || undefined,
        },
        signal,
      ),
  });

  const activeError = clientError || (passageQuery.error ? passageQuery.error.message : '');
  const statusAnnouncement = formatStatusAnnouncement(
    submittedRef,
    Boolean(submittedRef) && passageQuery.isPending,
    passageQuery.data,
  );

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const cleanedRef = draft.ref.trim();
    if (!cleanedRef) {
      setClientError(
        'Enter a Scripture reference to look up (for example, "John 3:16" or "Rom 8:25").',
      );
      refInputRef.current?.focus();
      return;
    }
    setClientError('');
    const nextUrl = buildScriptureUrl({
      ...draft,
      ref: cleanedRef,
    });
    if (nextUrl === location.pathname + location.search) {
      void passageQuery.refetch();
      return;
    }
    void navigate(nextUrl, { state: { readingRoomSearch: true }, preventScrollReset: true });
  }

  function applyFilterChange(patch: Partial<ScriptureFilterParams>) {
    const next: ScriptureFilterParams = { ...draft, ...patch };
    setDraft(next);
    if (submittedRef) {
      setClientError('');
      const nextUrl = buildScriptureUrl({ ...urlParams, ...patch, ref: submittedRef });
      if (nextUrl === location.pathname + location.search) {
        return;
      }
      const queryIdx = nextUrl.indexOf('?');
      pendingPreserveDraftRef.current = queryIdx >= 0 ? nextUrl.slice(queryIdx) : '';
      void navigate(nextUrl, { state: { readingRoomSearch: true }, preventScrollReset: true });
    }
  }

  function handleClear() {
    const emptyDraft: ScriptureFilterParams = {
      ref: '',
      book: '',
      workId: '',
      textType: '',
      resolutionKind: 'all',
      sourceKind: '',
    };
    pendingPreserveDraftRef.current = null;
    setDraft(emptyDraft);
    setClientError('');
    void navigate('/scripture', { state: { readingRoomSearch: true }, preventScrollReset: true });
    requestAnimationFrame(() => {
      refInputRef.current?.focus();
    });
  }

  return (
    <div className="scripture-passage-page">
      <PageState query={pageQuery}>
        {(page) => {
          const data = object(page.data);
          const versificationNote = text(
            data.versification_note,
            'Uses English Bible chapter and verse numbering; Hebrew and Septuagint versification mapping is deferred.',
          );
          const serverTextTypes = records(data.text_types)
            .map((item) => ({
              value: text(item.value),
              label: text(item.label),
            }))
            .filter((item) => item.value && item.label);
          const textTypeOptions = serverTextTypes.length ? serverTextTypes : DEFAULT_TEXT_TYPES;
          const hasCustomResolution =
            draft.resolutionKind &&
            !RESOLUTION_KIND_OPTIONS.some((opt) => opt.value === draft.resolutionKind);
          const hasCustomTextType =
            draft.textType && !textTypeOptions.some((opt) => opt.value === draft.textType);
          const hasCustomSourceKind =
            draft.sourceKind && draft.sourceKind !== 'heading' && draft.sourceKind !== 'paragraph';

          const result = passageQuery.data;

          return (
            <>
              <div className="page-intro">
                <p className="eyebrow">Scripture index</p>
                <h1>Scripture passages</h1>
                <p className="lede">
                  Find every book and section engaging a Scripture reading, keeping explicit
                  citations distinct from contextual references.
                </p>
                <p className="hint scripture-versification-note" id="scripture-versification-note">
                  <strong>Versification:</strong> {versificationNote}
                </p>
              </div>

              <div className="live-regions">
                <div className="live-region" role="status" aria-live="polite" aria-atomic="true">
                  {statusAnnouncement ? <p className="notice">{statusAnnouncement}</p> : null}
                </div>
                <div className="live-region" role="alert" aria-live="assertive" aria-atomic="true">
                  {activeError ? <p className="notice review-error">{activeError}</p> : null}
                </div>
              </div>

              <form
                className="search-form scripture-search-form"
                onSubmit={handleSubmit}
                noValidate
              >
                <label htmlFor={refInputId}>Scripture reference</label>
                <div className="search-row">
                  <input
                    ref={refInputRef}
                    id={refInputId}
                    name="ref"
                    type="search"
                    value={draft.ref}
                    onChange={(event) => setDraft({ ...draft, ref: event.target.value })}
                    placeholder="e.g. Rom 8:25, John 3:16, Isa 40, Jude 24"
                    aria-describedby={refHelpId}
                    aria-invalid={activeError ? 'true' : undefined}
                  />
                  <button type="submit">Find passage</button>
                </div>
                <p className="hint" id={refHelpId}>
                  Enter a book with chapter or verse (for example, “Rom 8:25” or “Isa 40–42”).
                  Standalone verse markers such as “v. 25” are indexed contextually within books,
                  but queries require a biblical book name.
                </p>

                <div className="form-grid scripture-filters-grid">
                  <div>
                    <label htmlFor={resolutionId}>Reference type</label>
                    <select
                      id={resolutionId}
                      name="resolution_kind"
                      value={draft.resolutionKind}
                      onChange={(event) =>
                        applyFilterChange({ resolutionKind: event.target.value })
                      }
                    >
                      {RESOLUTION_KIND_OPTIONS.map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                      {hasCustomResolution && (
                        <option value={draft.resolutionKind}>
                          Custom filter: {draft.resolutionKind}
                        </option>
                      )}
                    </select>
                  </div>

                  <div>
                    <label htmlFor={textTypeId}>Source / text type</label>
                    <select
                      id={textTypeId}
                      name="text_type"
                      value={draft.textType}
                      onChange={(event) => applyFilterChange({ textType: event.target.value })}
                    >
                      <option value="">All text types</option>
                      {textTypeOptions.map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                      {hasCustomTextType && (
                        <option value={draft.textType}>Custom filter: {draft.textType}</option>
                      )}
                    </select>
                  </div>

                  <div>
                    <label htmlFor={bookFilterId}>
                      Book filter <span className="optional">(optional)</span>
                    </label>
                    <input
                      id={bookFilterId}
                      name="book"
                      type="text"
                      value={draft.book}
                      onChange={(event) => setDraft({ ...draft, book: event.target.value })}
                      placeholder="Title or work ID"
                    />
                  </div>
                </div>

                {hasCustomSourceKind && (
                  <p className="hint">
                    Source kind URL filter active: <code>{draft.sourceKind}</code>
                  </p>
                )}

                {draft.workId.trim() && (
                  <p className="hint">
                    Work ID URL filter active: <code>{draft.workId.trim()}</code>
                  </p>
                )}

                {(submittedRef ||
                  draft.book ||
                  draft.workId ||
                  draft.textType ||
                  draft.resolutionKind !== 'all' ||
                  draft.sourceKind) && (
                  <div className="scripture-form-actions">
                    <button type="button" className="secondary" onClick={handleClear}>
                      Clear search &amp; filters
                    </button>
                  </div>
                )}
              </form>

              {!submittedRef && (
                <section className="scripture-idle-note" aria-label="About Scripture passage view">
                  <p className="hint">
                    Results group matching readings by book and source/text type (such as Scripture,
                    Commentary, or Quotation), showing whether each reference was stated explicitly
                    or inferred from its surrounding heading or chapter.
                  </p>
                </section>
              )}

              {result && (
                <section
                  className="scripture-results-section"
                  aria-label="Scripture passage results"
                >
                  <div className="results-summary scripture-results-summary">
                    <p>
                      <strong>
                        {result.query.normalized_ref || result.query.raw_text || submittedRef}
                      </strong>{' '}
                      — {result.total_matches} {result.total_matches === 1 ? 'match' : 'matches'}{' '}
                      across {result.total_books} {result.total_books === 1 ? 'book' : 'books'} (
                      {result.explicit_matches} explicit, {result.inferred_matches} inferred)
                    </p>
                    <p className="hint">{result.versification_note}</p>
                  </div>

                  {result.warnings.length > 0 && (
                    <div className="scripture-warnings" role="note" aria-label="Index notes">
                      {result.warnings.map((warning, idx) => (
                        <p key={idx} className="notice">
                          {warning}
                        </p>
                      ))}
                    </div>
                  )}

                  {result.books.length === 0 ? (
                    <div className="scripture-empty-state">
                      <p>
                        No indexed Scripture references matched{' '}
                        <strong>{result.query.normalized_ref || submittedRef}</strong> with the
                        current filters.
                      </p>
                      {(draft.textType ||
                        draft.resolutionKind !== 'all' ||
                        draft.book ||
                        draft.workId) && (
                        <button type="button" className="secondary" onClick={handleClear}>
                          Clear filters and try another reference
                        </button>
                      )}
                    </div>
                  ) : (
                    <div className="scripture-books-list">
                      {result.books.map((book) => {
                        const bookHeadingId = `scripture-book-${book.work_id}`;
                        return (
                          <section
                            key={book.work_id}
                            className="scripture-book-group"
                            aria-labelledby={bookHeadingId}
                          >
                            <div className="scripture-book-header">
                              <div>
                                <h2 id={bookHeadingId}>
                                  <Link to={`/books/${encodeURIComponent(book.work_id)}`}>
                                    {book.title}
                                  </Link>
                                </h2>
                                {(book.author || book.edition) && (
                                  <p className="attribution">
                                    {[book.author, book.edition].filter(Boolean).join(' · ')}
                                  </p>
                                )}
                              </div>
                              <div className="scripture-book-meta">
                                <p className="hint">
                                  {book.match_count} {book.match_count === 1 ? 'match' : 'matches'}{' '}
                                  ({book.explicit_count} explicit, {book.inferred_count} inferred)
                                </p>
                                {safeBookshareReaderHref(book.bookshare_reader_url) && (
                                  <BookshareReaderLink
                                    url={book.bookshare_reader_url}
                                    destinationCue={book.title}
                                    variant="inline"
                                  />
                                )}
                              </div>
                            </div>

                            {book.text_type_groups.map((group) => {
                              const groupHeadingId = `scripture-group-${book.work_id}-${group.text_type}`;
                              return (
                                <section
                                  key={group.text_type}
                                  className="scripture-text-type-group"
                                  aria-labelledby={groupHeadingId}
                                >
                                  <h3 id={groupHeadingId} className="scripture-text-type-heading">
                                    {group.text_type_label}{' '}
                                    <span className="muted">
                                      ({group.match_count}{' '}
                                      {group.match_count === 1 ? 'match' : 'matches'})
                                    </span>
                                  </h3>
                                  <ol className="scripture-match-list">
                                    {group.matches.map((match) => (
                                      <MatchCard
                                        key={match.id}
                                        match={match}
                                        bookTitle={book.title}
                                      />
                                    ))}
                                  </ol>
                                </section>
                              );
                            })}
                          </section>
                        );
                      })}
                    </div>
                  )}
                </section>
              )}
            </>
          );
        }}
      </PageState>
    </div>
  );
}
