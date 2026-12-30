import React, { useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import type { MagicCard } from '../types';
import { PreviewImage, imageUrl } from './MagicCard';

// Short names ("Caesar" for "Caesar, Legion's Emperor") shorter than this aren't matched:
// too likely to be ordinary words.
const MIN_SHORT_NAME = 5;

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/** Every name a card goes by in prose: full name, front face of a DFC, legendary short name. */
function namesOf(card: MagicCard): string[] {
  const front = card.name.split(' // ')[0];
  const short = front.split(',')[0];
  return [card.name, front, ...(short !== front && short.length >= MIN_SHORT_NAME ? [short] : [])];
}

export interface CardIndex {
  pattern: RegExp | null;
  byName: Map<string, MagicCard>;
}

export function buildCardIndex(cards: MagicCard[]): CardIndex {
  /** A regex matching any of these cards' names (longest first) and a lookup by lowercase name. */
  const byName = new Map<string, MagicCard>();
  for (const card of cards) {
    if (!card?.name) continue;
    for (const name of namesOf(card)) {
      if (!byName.has(name.toLowerCase())) byName.set(name.toLowerCase(), card);
    }
  }
  const names = [...byName.keys()].sort((a, b) => b.length - a.length).map(escapeRegExp);
  // Letters on either side would mean the name is part of a longer word.
  const pattern = names.length ? new RegExp(`(?<![\\p{L}\\d])(${names.join('|')})(?![\\p{L}\\d])`, 'giu') : null;
  return { pattern, byName };
}

export function CardMention({ card, children }: { card: MagicCard; children: React.ReactNode }): React.ReactElement {
  const [open, setOpen] = useState<boolean>(false);
  const normal = imageUrl(card, 'normal');
  const large = imageUrl(card, 'large');
  const show = open && Boolean(normal || large) && typeof document !== 'undefined';
  return (
    <>
      <span
        className="card-mention"
        tabIndex={0}
        title={card.name}
        onMouseEnter={() => setOpen(true)}
        onMouseLeave={() => setOpen(false)}
        onFocus={() => setOpen(true)}
        onBlur={() => setOpen(false)}
        onClick={() => setOpen((value) => !value)}
      >
        {children}
      </span>
      {show
        ? createPortal(
            <div className="card-hover-preview" aria-hidden="true">
              <PreviewImage name={card.name} fallbackUrl={normal} largeUrl={large} />
            </div>,
            document.body,
          )
        : null}
    </>
  );
}

export function CardMentions({
  text,
  index,
  skip,
}: {
  text: string;
  index: CardIndex;
  /** A card left plain, e.g. a win condition in its own description (its name is the heading). */
  skip?: string;
}): React.ReactElement {
  /** ``text`` with every deck card it names highlighted; hover, focus or tap shows the card. */
  const parts = useMemo(() => {
    if (!index.pattern || !text) return [text];
    const out: React.ReactNode[] = [];
    let last = 0;
    for (const match of text.matchAll(index.pattern)) {
      const start = match.index ?? 0;
      const card = index.byName.get(match[0].toLowerCase());
      if (!card || card.name === skip) continue;
      if (start > last) out.push(text.slice(last, start));
      out.push(
        <CardMention key={`${start}-${match[0]}`} card={card}>
          {match[0]}
        </CardMention>,
      );
      last = start + match[0].length;
    }
    if (last < text.length) out.push(text.slice(last));
    return out;
  }, [text, index, skip]);
  return <>{parts}</>;
}
