import { safeBookshareReaderHref } from '../data';

export function BookshareReaderLink({
  url,
  destinationCue,
  variant = 'button',
  className = '',
}: {
  url: unknown;
  destinationCue?: string;
  variant?: 'button' | 'inline';
  className?: string;
}) {
  const safeUrl = safeBookshareReaderHref(url);
  if (!safeUrl) return null;
  const trimmedCue = destinationCue?.trim() ?? '';
  const ariaLabel = trimmedCue
    ? `Open in Bookshare Reader — ${trimmedCue} (opens in a new tab)`
    : 'Open in Bookshare Reader (opens in a new tab)';
  const classes = [
    variant === 'button' ? 'button secondary' : 'text-link',
    'bookshare-reader-link',
    className,
  ]
    .filter(Boolean)
    .join(' ');
  return (
    <a
      className={classes}
      href={safeUrl}
      target="_blank"
      rel="noopener noreferrer"
      aria-label={ariaLabel}
    >
      Open in Bookshare Reader{' '}
      <span aria-hidden="true" className="bookshare-external-cue">
        ↗
      </span>
    </a>
  );
}
