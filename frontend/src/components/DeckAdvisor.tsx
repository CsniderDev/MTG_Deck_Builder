import React, { useMemo, useState } from 'react';
import {
  CUT_COUNT,
  addedCost,
  advisedDeckText,
  asDeck,
  deckSize,
  expectedDeckSize,
  finalDecklist,
  gamechangerCount,
  toggleAdd,
  toggleCut,
  toggleManaAdd,
  toggleManaCut,
  visibleCuts,
} from '../advice';
import type { AdviceCard, AdviceState, MagicCard } from '../types';
import { CardMention } from './CardMentions';
import { groupByType } from './DeckResult';
import DeckStats from './DeckStats';
import MagicCardItem from './MagicCard';
import TurnstileWidget, { TURNSTILE_ENABLED } from './TurnstileWidget';

export interface DeckAdvisorProps {
  advice: AdviceState;
  /** Picks changed (saved by the parent); given an update of the latest state, so quick
   *  clicks never overwrite each other. */
  onChange: (update: (current: AdviceState) => AdviceState) => void;
  /** New addition lists: "more" keeps the search, "alter" changes it as described. */
  onRefresh: (mode: 'more' | 'alter', alteration: string, turnstileToken?: string) => Promise<boolean>;
  refreshing?: boolean;
}

const SOURCE_LABEL: Record<AdviceCard['source'], string> = {
  ai: 'AI pick',
  scryfall: 'Scryfall',
  edhrec: 'EDHREC',
  mana: 'Mana base',
};

function AdviceTile({
  item,
  picked,
  action,
  onToggle,
}: {
  item: AdviceCard;
  picked: boolean;
  action: 'add' | 'cut';
  onToggle: () => void;
}): React.ReactElement {
  const count = item.card.count && item.card.count > 1 ? `${item.card.count}x ` : '';
  const verb = action === 'add' ? 'Add' : 'Cut';
  return (
    <li className={`advice-tile advice-tile--${action}${picked ? ' advice-tile--picked' : ''}`}>
      <div className="advice-tile__media">
        <MagicCardItem card={item.card} />
      </div>
      <div className="advice-tile__body">
        <div className="advice-tile__name">
          {count}
          {item.card.name}
        </div>
        <div className="advice-tile__meta">
          {item.card.price ? <span>${item.card.price}</span> : null}
          {item.played ? <span>{item.played}</span> : null}
          {item.game_changer ? <span className="advice-tile__gc">Game Changer</span> : null}
        </div>
        {item.reason ? <p className="advice-tile__reason">{item.reason}</p> : null}
        <button
          type="button"
          className={picked ? 'advice-toggle advice-toggle--on' : 'advice-toggle'}
          aria-pressed={picked}
          aria-label={`${picked ? 'Undo' : verb} ${item.card.name}`}
          onClick={onToggle}
        >
          {picked ? `✓ ${action === 'add' ? 'Adding' : 'Cutting'}` : verb}
        </button>
      </div>
    </li>
  );
}

function TileList({
  items,
  isPicked,
  action,
  onToggle,
  empty,
}: {
  items: AdviceCard[];
  isPicked: (item: AdviceCard) => boolean;
  action: 'add' | 'cut';
  onToggle: (item: AdviceCard) => void;
  empty?: string;
}): React.ReactElement {
  if (!items.length) return <p className="muted">{empty || 'Nothing here.'}</p>;
  return (
    <ul className="advice-tiles">
      {items.map((item) => (
        <AdviceTile
          key={`${item.source}-${item.card.name}`}
          item={item}
          picked={isPicked(item)}
          action={action}
          onToggle={() => onToggle(item)}
        />
      ))}
    </ul>
  );
}

function scryfallUrl(query: string): string {
  return `https://scryfall.com/search?q=${encodeURIComponent(query)}&order=edhrec`;
}

export default function DeckAdvisor({ advice, onChange, onRefresh, refreshing = false }: DeckAdvisorProps): React.ReactElement {
  const [alteration, setAlteration] = useState<string>('');
  const [copied, setCopied] = useState<boolean>(false);
  const [token, setToken] = useState<string>('');
  const [tokenReset, setTokenReset] = useState<number>(0);
  const { base, query } = advice;
  const commanders = [base.commander.name, base.secondary_commander?.name].filter(Boolean).join(' + ');

  const pickedAddNames = new Set(advice.pickedAdds.map((a) => a.card.name));
  // Picks from earlier lists; picks in the current lists show there.
  const listed = new Set([...advice.scryfallAdds, ...advice.aiAdds].map((a) => a.card.name));
  const earlierPicks = advice.pickedAdds.filter((a) => !listed.has(a.card.name));
  const final = useMemo(() => finalDecklist(advice), [advice]);
  const size = deckSize(final);
  const expected = expectedDeckSize(advice);
  const cuts = visibleCuts(advice);
  const spent = addedCost(advice);
  const gcCount = gamechangerCount(advice);
  const cutCount = advice.pickedCuts.length + advice.base.mana_cuts
    .filter((c) => advice.pickedManaCuts.includes(c.card.name))
    .reduce((sum, c) => sum + (c.card.count || 1), 0);
  const addCount = advice.pickedAdds.length + advice.pickedManaAdds.length;
  const waiting = TURNSTILE_ENABLED && !token;
  const hasMana = base.mana_cuts.length > 0 || base.mana_adds.length > 0;

  // The preview: the final deck plus the cards cut from it (struck through).
  const addedNames = new Set([...pickedAddNames, ...advice.pickedManaAdds]);
  const finalNames = new Set(final.map((c) => c.name));
  const removed: MagicCard[] = base.decklist
    .filter((card) => !finalNames.has(card.name))
    .map((card) => ({ ...card, count: card.count || 1 }));
  const reduced = new Map<string, number>();
  for (const card of base.decklist) {
    const after = final.find((c) => c.name === card.name);
    if (after && (after.count || 1) < (card.count || 1)) reduced.set(card.name, (card.count || 1) - (after.count || 1));
  }
  const removedNames = new Set(removed.map((c) => c.name));
  const preview = groupByType([...final, ...removed]);

  async function refresh(mode: 'more' | 'alter'): Promise<void> {
    const ok = await onRefresh(mode, mode === 'alter' ? alteration.trim() : '', token || undefined);
    if (token) setTokenReset((n) => n + 1);
    if (ok && mode === 'alter') setAlteration('');
  }

  async function copy(): Promise<void> {
    try {
      await navigator.clipboard.writeText(advisedDeckText(advice));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
    }
  }

  const statusClass = query.status === 'ok' ? 'advice-query' : `advice-query advice-query--${query.status}`;

  return (
    <section className="deck-advisor panel" aria-label="Suggestions">
      <header className="deck-advisor__header">
        <h2>Suggestions for {commanders}</h2>
        {base.summary ? <p>{base.summary}</p> : null}
        <p className="muted">
          Nothing changes until you pick: choose cards to add and cut, check the deck preview, then copy the
          new list.
        </p>
        {base.notes.length > 0 && (
          <ul className="deck-advisor__notes">
            {base.notes.map((note) => (
              <li key={note}>{note}</li>
            ))}
          </ul>
        )}
      </header>

      <div className="deck-advisor__layout">
        <div className="deck-advisor__lists">
          {earlierPicks.length > 0 && (
            <section aria-label="Picked to add">
              <h3>
                Picked from earlier suggestions <span className="category__count">({earlierPicks.length})</span>
              </h3>
              <p className="muted">Picks stay picked when you ask for new suggestions.</p>
              <TileList
                items={earlierPicks}
                isPicked={() => true}
                action="add"
                onToggle={(item) => onChange((s) => toggleAdd(s, item))}
              />
            </section>
          )}

          <section aria-label="Cards to consider adding">
            <h3>Cards to consider adding</h3>
            <div className={statusClass}>
              <div>
                <strong>Scryfall search:</strong> {query.description || 'Cards for your request'}
              </div>
              {query.query ? (
                <div className="advice-query__terms">
                  <code>{query.query}</code>
                  {query.full_query ? (
                    <a href={scryfallUrl(query.full_query)} target="_blank" rel="noreferrer">
                      Open on Scryfall
                    </a>
                  ) : null}
                </div>
              ) : null}
              {query.total > 0 ? (
                <div className="muted">
                  Showing {query.offset + 1}-{query.offset + advice.scryfallAdds.length} of {query.total} cards that fit
                  the deck.
                </div>
              ) : null}
              {query.message ? (
                <div className="advice-query__message" role="status">
                  {query.message}
                </div>
              ) : null}
            </div>
            <h4>From the Scryfall search</h4>
            <TileList
              items={advice.scryfallAdds}
              isPicked={(item) => pickedAddNames.has(item.card.name)}
              action="add"
              onToggle={(item) => onChange((s) => toggleAdd(s, item))}
              empty="The search found nothing new this time."
            />
            <h4>AI picks</h4>
            <TileList
              items={advice.aiAdds}
              isPicked={(item) => pickedAddNames.has(item.card.name)}
              action="add"
              onToggle={(item) => onChange((s) => toggleAdd(s, item))}
              empty="No AI picks passed the checks this time."
            />

            <div className="advice-refresh">
              <button
                type="button"
                className="secondary"
                disabled={refreshing || waiting}
                onClick={() => void refresh('more')}
              >
                {refreshing ? 'Finding more…' : query.next_offset != null ? 'More suggestions (next 10 from the search)' : 'More suggestions'}
              </button>
              <label className="field advice-refresh__alter">
                <span>Or change the search</span>
                <input
                  type="text"
                  value={alteration}
                  maxLength={1000}
                  onChange={(e) => setAlteration(e.target.value)}
                  placeholder="e.g. only creatures, cheaper cards, instants instead"
                />
              </label>
              <button
                type="button"
                className="secondary"
                disabled={refreshing || waiting || !alteration.trim()}
                onClick={() => void refresh('alter')}
              >
                Change search
              </button>
              <TurnstileWidget onTokenChange={setToken} action="advise" resetKey={tokenReset} />
            </div>
          </section>

          <section aria-label="Cards to consider cutting">
            <h3>Cards to consider cutting</h3>
            <p className="muted">
              Best cuts first. {CUT_COUNT} are shown; pick more than {CUT_COUNT} cards to add and more cuts appear
              to make room.
            </p>
            <TileList
              items={cuts}
              isPicked={(item) => advice.pickedCuts.includes(item.card.name)}
              action="cut"
              onToggle={(item) => onChange((s) => toggleCut(s, item.card.name))}
              empty="No cuts to suggest."
            />
          </section>

          {hasMana && (
            <section aria-label="Mana base">
              <h3>Mana base</h3>
              <div className="advice-mana">
                <div>
                  <h4>Lands to cut</h4>
                  <TileList
                    items={base.mana_cuts}
                    isPicked={(item) => advice.pickedManaCuts.includes(item.card.name)}
                    action="cut"
                    onToggle={(item) => onChange((s) => toggleManaCut(s, item.card.name))}
                  />
                </div>
                <div>
                  <h4>Lands to add</h4>
                  <TileList
                    items={base.mana_adds}
                    isPicked={(item) => advice.pickedManaAdds.includes(item.card.name)}
                    action="add"
                    onToggle={(item) => onChange((s) => toggleManaAdd(s, item.card.name))}
                  />
                </div>
              </div>
            </section>
          )}
        </div>

        <aside className="deck-advisor__preview" aria-label="Your deck with these changes">
          <button type="button" className="primary deck-copy" onClick={() => void copy()} aria-live="polite">
            {copied ? '✓ Copied!' : `Copy decklist (${size} cards)`}
          </button>
          <p className="deck-advisor__tally">
            {addCount} to add · {cutCount} to cut · {size}/{expected} cards
            {spent > 0 ? ` · new cards $${spent.toFixed(2)}` : ''}
            {advice.request.budget ? ` of $${advice.request.budget}` : ''}
          </p>
          {size !== expected && (
            <p className="advice-warning" role="status">
              {size > expected
                ? `${size - expected} card(s) over ${expected}: pick ${size - expected} more cut(s).`
                : `${expected - size} card(s) short of ${expected}: pick more cards to add.`}
            </p>
          )}
          {advice.request.budget != null && spent > advice.request.budget && (
            <p className="advice-warning">The picked cards cost more than your ${advice.request.budget} budget.</p>
          )}
          {base.gamechanger_limit != null && gcCount > base.gamechanger_limit && (
            <p className="advice-warning">
              {gcCount} Game Changers: bracket {base.bracket} allows {base.gamechanger_limit}.
            </p>
          )}
          <div className="advice-preview">
            {preview.map(([group, cards]) => (
              <div key={group} className="advice-preview__group">
                <h4>
                  {group}{' '}
                  <span className="category__count">
                    ({cards.filter((c) => !removedNames.has(c.name)).reduce((sum, c) => sum + (c.count || 1), 0)})
                  </span>
                </h4>
                <ul>
                  {cards.map((card) => {
                    const gone = removedNames.has(card.name);
                    const added = addedNames.has(card.name);
                    const fewer = reduced.get(card.name);
                    const cls = gone ? 'advice-row advice-row--cut' : added ? 'advice-row advice-row--added' : 'advice-row';
                    return (
                      <li key={card.name} className={cls}>
                        <span className="advice-row__count">{gone ? '−' : added ? '+' : ''}{card.count || 1}</span>{' '}
                        <CardMention card={card}>{card.name}</CardMention>
                        {fewer ? <span className="muted"> (−{fewer})</span> : null}
                      </li>
                    );
                  })}
                </ul>
              </div>
            ))}
          </div>
          <DeckStats deck={asDeck(advice, final)} />
        </aside>
      </div>
      {/* Small screens: the preview is below every list, so the tally and copy stay in reach. */}
      <div className="deck-advisor__bar" aria-hidden="true">
        <span>
          {addCount} add · {cutCount} cut · {size}/{expected}
        </span>
        <button type="button" className="primary" tabIndex={-1} onClick={() => void copy()}>
          {copied ? '\u2713 Copied!' : 'Copy decklist'}
        </button>
      </div>
    </section>
  );
}
