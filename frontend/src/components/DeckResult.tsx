import React, { useEffect, useMemo, useRef, useState } from 'react';
import type { DeckResponse, DeckSubstitution, MagicCard } from '../types';
import MagicCardItem from './MagicCard';
import DeckStats from './DeckStats';
import DeckDiff from './DeckDiff';
import DeckGuide from './DeckGuide';
import TurnstileWidget, { TURNSTILE_ENABLED } from './TurnstileWidget';
import BudgetField, { parseBudget } from './BudgetField';

// Basics have no cut button: the land count and basic balance decide them.
const BASIC_LANDS = new Set(
  ['Plains', 'Island', 'Swamp', 'Mountain', 'Forest', 'Wastes'].flatMap((name) => [name, `Snow-Covered ${name}`]),
);
// Sent when cards are picked to cut but the request box is empty.
export const CUT_ONLY_REQUEST = 'Cut the selected cards and replace each with a card that does the same job.';
// Section links shown on small screens, where the sections stack.
const JUMP_LINKS = [
  { id: 'deck-cards', label: 'Cards' },
  { id: 'deck-revamp', label: 'Revamp' },
  { id: 'deck-guide', label: 'Guide' },
  { id: 'deck-stats', label: 'Stats' },
];

// Display groups, in on-screen order. A card with several types goes in the first
// matching group by TYPE_PRIORITY (e.g. an artifact creature is a Creature).
const TYPE_GROUPS = ['Creature', 'Planeswalker', 'Battle', 'Instant', 'Sorcery', 'Artifact', 'Enchantment', 'Land'];
const TYPE_PRIORITY = ['Land', 'Creature', 'Planeswalker', 'Battle', 'Artifact', 'Enchantment', 'Instant', 'Sorcery'];
const GROUP_LABELS: Record<string, string> = {
  Creature: 'Creatures',
  Planeswalker: 'Planeswalkers',
  Battle: 'Battles',
  Instant: 'Instants',
  Sorcery: 'Sorceries',
  Artifact: 'Artifacts',
  Enchantment: 'Enchantments',
  Land: 'Lands',
};

export function cardTypeGroup(card: MagicCard): string {
  /** Main card type of the front face; falls back to the backend category without a type line. */
  const typeLine = (card.type_line || card.card_faces?.[0]?.type_line || '').split('//')[0];
  if (!typeLine.trim()) return card.category || 'Other';
  // Drop subtypes ("Creature — Goblin") so a subtype never decides the group.
  const mainTypes = typeLine.split(/\s+[—-]\s+/)[0].toLowerCase().split(/\s+/);
  return TYPE_PRIORITY.find((type) => mainTypes.includes(type.toLowerCase())) || 'Other';
}

export function groupByType(cards: MagicCard[]): [string, MagicCard[]][] {
  /** Group cards by main type, ordered by TYPE_GROUPS, each group sorted by name. */
  const groups = new Map<string, MagicCard[]>();
  for (const card of cards) {
    const group = cardTypeGroup(card);
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group)!.push(card);
  }
  const rank = (group: string): number => {
    const idx = TYPE_GROUPS.indexOf(group);
    return idx === -1 ? TYPE_GROUPS.length : idx;
  };
  return [...groups.entries()]
    .sort(([a], [b]) => rank(a) - rank(b))
    .map(([group, list]) => [GROUP_LABELS[group] || group, [...list].sort((x, y) => x.name.localeCompare(y.name))]);
}

export function buildDeckText(deck: DeckResponse): string {
  /**
   * Convert a rendered deck into a text decklist suitable for clipboard export.
   * The command zone comes first under a "// COMMANDER" header (ManaBox's own export format) (both partners when there
   * are two), then a blank line and the 99, so apps like ManaBox put the commander in its
   * commander slot. The app's own decklist import skips "//" lines.
   */
  const lines: string[] = ['// COMMANDER', `1 ${deck.commander.name}`];
  if (deck.secondary_commander) {
    lines.push(`1 ${deck.secondary_commander.name}`);
  }
  lines.push('');
  for (const [, cards] of groupByType(deck.decklist)) {
    for (const card of cards) lines.push(`${card.count} ${card.name}`);
  }
  return lines.join('\n');
}

export interface DeckResultProps {
  deck: DeckResponse;
  /** ``upgradeBudget`` caps what this revision's added cards cost (USD); omitted when blank. */
  onRevamp: (
    changeRequest: string,
    turnstileToken?: string,
    upgradeBudget?: number,
    selectedCuts?: string[],
  ) => Promise<boolean>;
  onRevertSubstitution: (substitution: DeckSubstitution) => void;
  revamping?: boolean;
  /** A change request typed before a refresh, restored into the box. */
  initialChangeRequest?: string;
  /** Called as the change request is typed, so App can save it across a refresh. */
  onChangeRequestDraft?: (text: string) => void;
  /** The upgrade budget typed before a refresh, and its draft callback. */
  initialRevampBudget?: string;
  onRevampBudgetDraft?: (text: string) => void;
  /** Cards picked to cut before a refresh, and the callback that saves the picks. */
  initialSelectedCuts?: string[];
  onSelectedCutsDraft?: (names: string[]) => void;
}

export default function DeckResult({
  deck,
  onRevamp,
  onRevertSubstitution,
  revamping,
  initialChangeRequest = '',
  onChangeRequestDraft,
  initialRevampBudget = '',
  onRevampBudgetDraft,
  initialSelectedCuts = [],
  onSelectedCutsDraft,
}: DeckResultProps): React.ReactElement {
  /** Render the current deck, explanation, and revamp controls. */
  const [changeRequest, setChangeRequestState] = useState<string>(initialChangeRequest);
  const [revampBudget, setRevampBudgetState] = useState<string>(initialRevampBudget);

  function setChangeRequest(text: string): void {
    setChangeRequestState(text);
    onChangeRequestDraft?.(text);
  }

  function setRevampBudget(text: string): void {
    setRevampBudgetState(text);
    onRevampBudgetDraft?.(text);
  }
  const [selectedCuts, setSelectedCutsState] = useState<string[]>(initialSelectedCuts);
  // The latest picks, so two quick taps don't both start from the same list.
  const cutsRef = useRef<string[]>(initialSelectedCuts);
  const [planOpen, setPlanOpen] = useState<boolean>(false);

  function setSelectedCuts(names: string[]): void {
    cutsRef.current = names;
    setSelectedCutsState(names);
    onSelectedCutsDraft?.(names);
  }

  function toggleCut(name: string): void {
    const current = cutsRef.current;
    setSelectedCuts(current.includes(name) ? current.filter((n) => n !== name) : [...current, name]);
  }

  // A pick whose card has left the deck (a revision, a reverted swap) is dropped.
  useEffect(() => {
    const inDeck = new Set(deck.decklist.map((card) => card.name));
    const kept = selectedCuts.filter((name) => inDeck.has(name));
    if (kept.length !== selectedCuts.length) setSelectedCuts(kept);
  }, [deck.decklist]); // eslint-disable-line react-hooks/exhaustive-deps

  const cutSet = useMemo(() => new Set(selectedCuts), [selectedCuts]);
  const [copied, setCopied] = useState<boolean>(false);
  const [turnstileToken, setTurnstileToken] = useState<string>('');
  const [turnstileReset, setTurnstileReset] = useState<number>(0);

  const decklistText = useMemo(() => buildDeckText(deck), [deck]);
  const commandZoneSize = deck.secondary_commander ? 2 : 1;
  const totalCards =
    deck.decklist.reduce((sum, c) => sum + (c.count || 1), 0) + commandZoneSize;

  async function handleCopy(): Promise<void> {
    /** Copy the current decklist text to the clipboard and flash success state. */
    try {
      await navigator.clipboard.writeText(decklistText);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  }

  const waitingForCheck = TURNSTILE_ENABLED && !turnstileToken;

  async function handleRevampSubmit(event: React.FormEvent<HTMLFormElement>): Promise<void> {
    /** Submit the inline revamp request and clear the text field only after success. */
    event.preventDefault();
    // Ctrl+Enter submits the form directly, so the disabled button alone doesn't stop it.
    if (waitingForCheck || revamping) return;
    const text = changeRequest.trim() || (selectedCuts.length ? CUT_ONLY_REQUEST : '');
    if (!text) return;
    // Only pass the optional arguments that are set, so callers/tests that assert on
    // onRevamp's call args aren't affected when Turnstile, the budget or cuts aren't used.
    const upgradeBudget = parseBudget(revampBudget);
    const args: [string, string?, number?, string[]?] = [
      text,
      turnstileToken || undefined,
      upgradeBudget,
      selectedCuts.length ? selectedCuts : undefined,
    ];
    while (args.length > 1 && args[args.length - 1] === undefined) args.pop();
    const succeeded = await onRevamp(...args);
    // The token is single-use, whether or not the revision worked.
    if (turnstileToken) setTurnstileReset((n) => n + 1);
    if (succeeded) {
      setChangeRequest('');
      setRevampBudget('');
      setSelectedCuts([]);
    }
  }

  const grouped = useMemo(() => groupByType(deck.decklist), [deck.decklist]);

  return (
    <section className="deck-result">
      <header className="deck-result__header">
        <div className="commander-showcase">
          <div className="commander-image">
            <MagicCardItem
              card={deck.commander as MagicCard}
              disableHover={true}
            />
          </div>
          {deck.secondary_commander && (
            <div className="commander-image commander-image--secondary">
              <MagicCardItem
                card={deck.secondary_commander as MagicCard}
                disableHover={true}
              />
            </div>
          )}
        </div>
        <div className="commander-header">
          <p className="eyebrow">Commander deck</p>
          <h2>
            {deck.secondary_commander ? `${deck.commander.name} + ${deck.secondary_commander.name}` : deck.commander.name}{' '}
            <span className="badge">v{deck.version}</span>
          </h2>
          <p className="deck-meta">
            <span className="chip">Bracket {deck.bracket}</span>{' '}
            <span className="deck-meta__bracket">{deck.bracket_description}</span>
          </p>
          <p className="muted">
            {totalCards} cards total · source: {deck.source}
          </p>
          {deck.plan?.strategy && (
            <div className={`deck-plan deck-plan--foldable${planOpen ? ' deck-plan--open' : ''}`}>
              <p>
                <strong>Game plan:</strong> {deck.plan.strategy}
              </p>
              <button type="button" className="link-button deck-plan__more" onClick={() => setPlanOpen(!planOpen)}>
                {planOpen ? 'Show less' : 'Show more'}
              </button>
            </div>
          )}
        </div>
      </header>

      <nav className="deck-jump" aria-label="Jump to a section">
        {JUMP_LINKS.filter((link) => link.id !== 'deck-guide' || deck.guide).map((link) => (
          <a key={link.id} href={`#${link.id}`}>
            {link.label}
          </a>
        ))}
      </nav>

      <div className="deck-result__stats" id="deck-stats">
        <DeckStats deck={deck} />
      </div>
      <div className="deck-result__guide" id="deck-guide">
        <DeckGuide deck={deck} />
      </div>
      {deck?.substitutions?.length ? (
        <div className="deck-result__diff">
          <DeckDiff substitutions={deck.substitutions} onRevertSubstitution={onRevertSubstitution} />
        </div>
      ) : null}
      <div className="deck-result__body">
        <div className="deck-list" id="deck-cards">
          {grouped.map(([cat, cards]) => (
            <div className="category" key={cat}>
              <h3>
                {cat} <span className="category__count">({cards.reduce((sum, c) => sum + (c.count || 1), 0)})</span>
              </h3>
              <ul className="card-stack-list">
                {cards.map((card) => {
                  const picked = cutSet.has(card.name);
                  return (
                    <li key={card.name} className={`card-stack-item${picked ? ' card-stack-item--cut' : ''}`}>
                      <div className="card-stack-media">
                        <MagicCardItem card={card as MagicCard} />
                      </div>
                      <div className="card-label">
                        <span className="count">{card.count}x</span>
                        <span className="card-label__name">{card.name}</span>
                        {!BASIC_LANDS.has(card.name) && (
                          <button
                            type="button"
                            className="cut-toggle"
                            aria-pressed={picked}
                            aria-label={picked ? `Keep ${card.name}` : `Cut ${card.name}`}
                            title={picked ? 'Keep this card' : 'Cut this card in the next revision'}
                            onClick={() => toggleCut(card.name)}
                          >
                            {picked ? 'Keep' : '\u2715'}
                          </button>
                        )}
                      </div>
                    </li>
                  );
                })}
              </ul>
            </div>
          ))}
        </div>

        <aside className="deck-explanation">
          {/* Here rather than in the header: the panel stays in view beside the list as you scroll. */}
          <button type="button" className="secondary deck-copy" onClick={handleCopy} aria-live="polite">
            {copied ? '\u2713 Copied!' : `Copy decklist (${totalCards} cards)`}
          </button>
          {deck.plan?.budget != null && (
            <p className="deck-plan">
              <strong>Budget:</strong> ${deck.plan.budget.toFixed(2)} cap on the 99 (kept on every revision)
            </p>
          )}
          {(deck.revision || !deck.guide) && (
            <>
              <h3>{deck.revision ? `What changed in v${deck.version}` : 'Explanation'}</h3>
              {deck.explanation.split(/\n+/).map((paragraph, idx) => (
                <p key={idx}>{paragraph}</p>
              ))}
            </>
          )}

          <h3 id="deck-revamp">Revamp this deck</h3>
          <form onSubmit={handleRevampSubmit}>
            {selectedCuts.length ? (
              <div className="cut-picks">
                <div className="cut-picks__header">
                  <span>
                    Cutting {selectedCuts.length} card{selectedCuts.length === 1 ? '' : 's'}
                  </span>
                  <button type="button" className="link-button" onClick={() => setSelectedCuts([])}>
                    Clear
                  </button>
                </div>
                <ul aria-label="Cards to cut">
                  {selectedCuts.map((name) => (
                    <li key={name}>
                      {name}
                      <button type="button" aria-label={`Keep ${name}`} onClick={() => toggleCut(name)}>
                        {'\u00d7'}
                      </button>
                    </li>
                  ))}
                </ul>
                <p className="field__hint">Each one is replaced by a card that does the same job.</p>
              </div>
            ) : (
              <p className="field__hint cut-picks__tip">
                Tip: use {'\u2715'} next to a card in the list to cut it.
              </p>
            )}
            <BudgetField
              id="revamp-budget"
              value={revampBudget}
              onChange={setRevampBudget}
              label="Upgrade budget"
              hint="Caps what the cards added cost, lands included. Cards taken out don't add to it."
              placeholder={
                deck.plan?.budget != null
                  ? `Blank: keep the deck's $${deck.plan.budget.toFixed(2)} cap`
                  : 'Blank: a budget in your request, or no limit'
              }
            />
            <textarea
              aria-label="Change request"
              className="revamp-request"
              rows={5}
              value={changeRequest}
              onChange={(e) => setChangeRequest(e.target.value)}
              onKeyDown={(e) => {
                // Enter adds a new line; Ctrl/Cmd+Enter submits.
                if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
                  e.preventDefault();
                  e.currentTarget.form?.requestSubmit();
                }
              }}
              placeholder="e.g. 'Swap out the infinite combos, add more board wipes, lower the curve.' (Ctrl+Enter to submit)"
            />
            <TurnstileWidget onTokenChange={setTurnstileToken} action="revamp" resetKey={turnstileReset} />
            <button
              type="submit"
              className="primary"
              disabled={revamping || waitingForCheck || (!changeRequest.trim() && !selectedCuts.length)}
            >
              {revamping && <span className="spinner" aria-hidden="true" />}
              {revamping ? 'Revamping…' : `Generate v${deck.version + 1}`}
            </button>
            {!revamping && waitingForCheck && (
            <p className="muted turnstile-wait" role="status">
              Checking you're human…
            </p>
          )}
          </form>
        </aside>
      </div>

      {deck.notes?.length > 0 && (
        // Last on the page and closed: the notes are details of how the deck was put together.
        <details className="notes deck-result__notes">
          <summary>Build notes ({deck.notes.length})</summary>
          <ul>
            {deck.notes.map((note, idx) => (
              <li key={idx}>{note}</li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}
