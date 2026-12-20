import React, { useEffect, useState } from 'react';
import BudgetField, { parseBudget } from './BudgetField';
import { BRACKETS } from './DeckForm';
import TurnstileWidget, { TURNSTILE_ENABLED } from './TurnstileWidget';
import { imageUrl } from './MagicCard';
import type {
  BracketLevel,
  CommanderSuggestion,
  DeckFormValues,
  InspirationDraft,
  SuggestCommandersPayload,
} from '../types';

export const EMPTY_INSPIRATION: InspirationDraft = {
  prompt: '',
  bracket: 2,
  budget: '',
  suggestions: [],
  selected: null,
};

const COLOR_NAMES: Record<string, string> = { W: 'White', U: 'Blue', B: 'Black', R: 'Red', G: 'Green' };

export interface InspirationFormProps {
  initial?: InspirationDraft | null;
  /** Called as anything changes, so App can save it across a refresh. */
  onDraftChange?: (draft: InspirationDraft) => void;
  /** Fetch suggestions; resolves to null when the request failed (App shows the error). */
  onSuggest: (payload: SuggestCommandersPayload) => Promise<CommanderSuggestion[] | null>;
  /** Build the deck: the picked commander with the idea as its concept. */
  onBuild: (values: DeckFormValues) => void;
  /** A build is running. */
  loading?: boolean;
}

function ColorIdentity({ colors }: { colors?: string[] }): React.ReactElement {
  const list = (colors ?? []).filter((c) => COLOR_NAMES[c]);
  const label = list.length ? list.map((c) => COLOR_NAMES[c]).join(', ') : 'Colorless';
  return (
    <span className="color-identity" aria-label={`Colors: ${label}`} title={label}>
      {list.length
        ? list.map((c) => <span key={c} className={`mana-pip mana-pip--${c}`}>{c}</span>)
        : <span className="mana-pip mana-pip--C">C</span>}
    </span>
  );
}

export default function InspirationForm({
  initial,
  onDraftChange,
  onSuggest,
  onBuild,
  loading,
}: InspirationFormProps): React.ReactElement {
  /** Describe a deck without a commander, pick one of five suggested commanders, then build. */
  const start = initial ?? EMPTY_INSPIRATION;
  const [prompt, setPrompt] = useState<string>(start.prompt);
  const [bracket, setBracket] = useState<BracketLevel>(start.bracket);
  const [budget, setBudget] = useState<string>(start.budget);
  const [suggestions, setSuggestions] = useState<CommanderSuggestion[]>(start.suggestions);
  const [selected, setSelected] = useState<string | null>(start.selected);
  const [suggesting, setSuggesting] = useState<boolean>(false);
  const [turnstileToken, setTurnstileToken] = useState<string>('');
  const [turnstileReset, setTurnstileReset] = useState<number>(0);

  useEffect(() => {
    onDraftChange?.({ prompt, bracket, budget, suggestions, selected });
    // onDraftChange is a callback prop; reporting on its identity changes isn't needed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [prompt, bracket, budget, suggestions, selected]);

  // Finding commanders spends the token; Build waits the second or two for the next one.
  const waitingForCheck = TURNSTILE_ENABLED && !turnstileToken;

  function spendToken(): string | undefined {
    /** Turnstile tokens work once: use the current one and have the widget issue another. */
    const token = turnstileToken || undefined;
    if (token) setTurnstileReset((n) => n + 1);
    return token;
  }

  async function findCommanders(different: boolean): Promise<void> {
    if (!prompt.trim() || suggesting || waitingForCheck) return;
    setSuggesting(true);
    const payload: SuggestCommandersPayload = { prompt: prompt.trim(), bracket };
    const budgetValue = parseBudget(budget);
    if (budgetValue !== undefined) payload.budget = budgetValue;
    if (different) payload.exclude = suggestions.map((s) => s.card.name);
    const token = spendToken();
    if (token) payload.turnstile_token = token;
    try {
      const found = await onSuggest(payload);
      if (found) {
        setSuggestions(found);
        setSelected(null);
      }
    } finally {
      setSuggesting(false);
    }
  }

  function handleSubmit(event: React.FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    void findCommanders(false);
  }

  function handleBuild(): void {
    if (!selected || !prompt.trim() || waitingForCheck) return;
    const values: DeckFormValues = { commander: selected, bracket, prompt: prompt.trim() };
    const budgetValue = parseBudget(budget);
    if (budgetValue !== undefined) values.budget = budgetValue;
    const token = spendToken();
    if (token) values.turnstile_token = token;
    onBuild(values);
  }

  const busy = suggesting || Boolean(loading);

  return (
    <>
      <form className="deck-form panel" onSubmit={handleSubmit}>
        <label className="field field--full">
          <span>What should your deck do?</span>
          <textarea
            rows={5}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            placeholder="Describe the deck you'd love to play - no commander needed. e.g. 'Steal my opponents' creatures and turn them against them' or 'A dragon deck that ramps into huge flyers.'"
          />
        </label>

        <label className="field">
          <span>Bracket level</span>
          <select value={bracket} onChange={(e) => setBracket(Number(e.target.value) as BracketLevel)}>
            {BRACKETS.map((b) => (
              <option key={b.value} value={b.value}>
                {b.label}
              </option>
            ))}
          </select>
        </label>

        <BudgetField
          id="inspiration-budget"
          value={budget}
          onChange={setBudget}
          label="Budget"
          hint="Covers the whole deck, commander included. Commanders that would use up much of it are skipped."
          placeholder="Blank: a budget in your idea, or no limit"
        />

        <div className="form-actions field--full">
          {/* No action: the same token can find commanders or build the deck. */}
          <TurnstileWidget onTokenChange={setTurnstileToken} resetKey={turnstileReset} />
          <button type="submit" className={suggestions.length ? 'secondary' : 'primary'} disabled={busy || waitingForCheck || !prompt.trim()}>
            {suggesting && <span className="spinner" aria-hidden="true" />}
            {suggesting ? 'Finding commanders…' : suggestions.length ? 'Find new commanders for this idea' : 'Find commanders'}
          </button>
        </div>
      </form>

      {suggestions.length > 0 && (
        <section className="commander-picks panel" aria-label="Suggested commanders">
          <div className="commander-picks__header">
            <div>
              <h2>Pick your commander</h2>
              <p className="muted">Each one leads your idea differently. Choose one, then build the deck.</p>
            </div>
            <button type="button" className="secondary" onClick={() => void findCommanders(true)} disabled={busy || waitingForCheck}>
              Show 5 different commanders
            </button>
          </div>
          <div className="commander-picks__grid" role="radiogroup" aria-label="Commanders">
            {suggestions.map(({ card, reason }) => {
              const picked = selected === card.name;
              const art = imageUrl(card, 'normal');
              return (
                <button
                  key={card.name}
                  type="button"
                  role="radio"
                  aria-checked={picked}
                  className={`commander-pick${picked ? ' commander-pick--selected' : ''}`}
                  onClick={() => setSelected(card.name)}
                >
                  {art ? <img className="commander-pick__art" src={art} alt="" loading="lazy" /> : null}
                  <span className="commander-pick__body">
                    <span className="commander-pick__name">{card.name}</span>
                    <span className="commander-pick__meta">
                      <ColorIdentity colors={card.color_identity} />
                      {card.price != null && card.price !== '' && <span className="commander-pick__price">${Number(card.price).toFixed(2)}</span>}
                    </span>
                    {reason && <span className="commander-pick__reason">{reason}</span>}
                  </span>
                </button>
              );
            })}
          </div>
          <div className="commander-picks__actions">
            <button
              type="button"
              className="primary"
              onClick={handleBuild}
              disabled={busy || waitingForCheck || !selected || !prompt.trim()}
            >
              {loading && <span className="spinner" aria-hidden="true" />}
              {loading ? 'Building deck…' : selected ? `Build deck with ${selected}` : 'Pick a commander to build'}
            </button>
            {!busy && waitingForCheck && (
            <p className="muted turnstile-wait" role="status">
              Checking you're human…
            </p>
          )}
          </div>
        </section>
      )}
    </>
  );
}
