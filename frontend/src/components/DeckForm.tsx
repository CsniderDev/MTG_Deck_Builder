import React, { useEffect, useRef, useState } from 'react';
import BudgetField, { parseBudget } from './BudgetField';
import CommanderAutocomplete from './CommanderAutocomplete';
import TurnstileWidget, { TURNSTILE_ENABLED } from './TurnstileWidget';
import { fetchCommanderCompanionOptions } from '../api';
import type { BracketLevel, DeckFormMode, DeckFormValues, ExistingDeckFormValues } from '../types';

interface BracketOption {
  value: BracketLevel;
  label: string;
}

// Commander Brackets as of the December 14, 2026 update (the server holds the full rules).
export const BRACKETS: ReadonlyArray<BracketOption> = [
  { value: 1, label: '1 - Exhibition (theme over power, no Game Changers)' },
  { value: 2, label: '2 - Battlecruiser (casual, no Game Changers)' },
  { value: 3, label: '3 - Clash (up to 3 Game Changers, no fast mana or 2-card combos)' },
  { value: 4, label: '4 - High-Power (up to 6 Game Changers, 3 fast mana)' },
  { value: 5, label: '5 - Unlimited (anything goes, incl. cEDH)' },
];

export interface DeckFormProps {
  mode?: DeckFormMode;
  onSubmit: (values: DeckFormValues | ExistingDeckFormValues) => void;
  loading?: boolean;
  initial?: Partial<ExistingDeckFormValues> | null;
  /** Called with the fields as they're typed, so App can save them across a refresh. */
  onDraftChange?: (mode: DeckFormMode, values: Partial<ExistingDeckFormValues>) => void;
}

export default function DeckForm({
  mode = 'build',
  onSubmit,
  loading,
  initial,
  onDraftChange,
}: DeckFormProps): React.ReactElement {
  /** Render the shared deck form for both new builds and imported-deck revisions. */
  const isExistingMode = mode === 'existing';
  const [commander, setCommander] = useState<string>(initial?.commander ?? '');
  const [bracket, setBracket] = useState<BracketLevel>(initial?.bracket ?? 2);
  const [prompt, setPrompt] = useState<string>(initial?.prompt ?? '');
  const [budget, setBudget] = useState<string>(initial?.budget != null ? String(initial.budget) : '');
  const [decklistText, setDecklistText] = useState<string>(initial?.decklist_text ?? '');
  const [optimizeManaBase, setOptimizeManaBase] = useState<boolean>(initial?.optimize_mana_base ?? false);
  const [secondaryCommander, setSecondaryCommander] = useState<string>(initial?.secondary_commander ?? '');
  const [secondaryLabel, setSecondaryLabel] = useState<string>('');
  const [secondaryOptions, setSecondaryOptions] = useState<string[]>([]);
  const [turnstileToken, setTurnstileToken] = useState<string>('');
  const [turnstileReset, setTurnstileReset] = useState<number>(0);

  useEffect(() => {
    setCommander(initial?.commander ?? '');
    setBracket(initial?.bracket ?? 2);
    setPrompt(initial?.prompt ?? '');
    setBudget(initial?.budget != null ? String(initial.budget) : '');
    setDecklistText(initial?.decklist_text ?? '');
    setOptimizeManaBase(initial?.optimize_mana_base ?? false);
    setSecondaryCommander(initial?.secondary_commander ?? '');
  }, [initial, mode]);

  // Report the fields as they change. Skip the render where the workflow switched: its
  // fields still hold the other workflow's values until the reset above applies.
  const reportedMode = useRef<DeckFormMode>(mode);
  useEffect(() => {
    if (reportedMode.current !== mode) {
      reportedMode.current = mode;
      return;
    }
    onDraftChange?.(mode, {
      commander,
      secondary_commander: secondaryCommander || undefined,
      bracket,
      prompt,
      budget: parseBudget(budget),
      ...(mode === 'existing' ? { decklist_text: decklistText, optimize_mana_base: optimizeManaBase } : {}),
    });
    // onDraftChange is a callback prop; reporting on its identity changes isn't needed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [commander, secondaryCommander, bracket, prompt, budget, decklistText, optimizeManaBase, mode]);

  useEffect(() => {
    const trimmedCommander = commander.trim();
    if (trimmedCommander.length < 2) {
      setSecondaryCommander('');
      setSecondaryLabel('');
      setSecondaryOptions([]);
      return undefined;
    }

    const controller = new AbortController();
    fetchCommanderCompanionOptions(trimmedCommander, { signal: controller.signal })
      .then((payload) => {
        if (controller.signal.aborted) return;
        const options = payload.options || [];
        setSecondaryLabel(payload.relationship || 'Secondary commander');
        setSecondaryOptions(options);
        setSecondaryCommander((current) => (current && options.includes(current) ? current : ''));
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setSecondaryCommander('');
        setSecondaryLabel('');
        setSecondaryOptions([]);
      });

    return () => controller.abort();
  }, [commander]);


  const waitingForCheck = TURNSTILE_ENABLED && !turnstileToken;

  function handleSubmit(event: React.FormEvent<HTMLFormElement>): void {
    /** Package the form values into the correct payload for the active workflow. */
    event.preventDefault();
    if (waitingForCheck) return;
    if (!commander.trim()) return;
    if (isExistingMode && !decklistText.trim()) return;
    const commonValues: DeckFormValues = {
      commander: commander.trim(),
      secondary_commander: secondaryCommander.trim() || undefined,
      bracket,
      prompt: prompt.trim(),
      turnstile_token: turnstileToken || undefined,
    };
    const budgetValue = parseBudget(budget);
    if (budgetValue !== undefined) commonValues.budget = budgetValue;
    // Commander lines in a pasted list are dropped when App parses it (parseDecklistText).
    onSubmit(
      isExistingMode
        ? { ...commonValues, decklist_text: decklistText.trim(), optimize_mana_base: optimizeManaBase }
        : commonValues,
    );
    // The token is single-use: get a fresh one for the next request.
    if (turnstileToken) setTurnstileReset((n) => n + 1);
  }

  return (
    <form className="deck-form panel" onSubmit={handleSubmit}>
      <label className="field">
        <span>Commander</span>
        <CommanderAutocomplete
          value={commander}
          onChange={setCommander}
          placeholder="e.g. Atraxa, Praetors' Voice"
          required
        />
      </label>

      <label className="field">
        <span>Bracket level</span>
        <select
          value={bracket}
          onChange={(e) => setBracket(Number(e.target.value) as BracketLevel)}
        >
          {BRACKETS.map((b) => (
            <option key={b.value} value={b.value}>
              {b.label}
            </option>
          ))}
        </select>
      </label>

      {secondaryOptions.length > 0 && (
        <label className="field field--full">
          <span>{secondaryLabel || 'Secondary commander / background'}</span>
          <CommanderAutocomplete
            value={secondaryCommander}
            onChange={setSecondaryCommander}
            placeholder={`Select a valid ${secondaryLabel.toLowerCase() || 'option'}`}
            localSuggestions={secondaryOptions}
            commanderOnly={false}
          />
        </label>
      )}

      <BudgetField
        id={isExistingMode ? 'existing-budget' : 'build-budget'}
        value={budget}
        onChange={setBudget}
        label={isExistingMode ? 'Budget for new cards' : 'Budget'}
        hint={
          isExistingMode
            ? 'What the cards you add may cost in total; no suggestion costs more than a quarter of it.'
            : 'Covers the whole deck: the command zone, the 99 and the basic lands.'
        }
        placeholder={
          isExistingMode
            ? 'Blank: no limit'
            : 'Blank: a budget in your concept, or no limit'
        }
      />

      <label className="field field--full">
        <span>{isExistingMode ? 'What do you want from this deck? (optional)' : 'Deck concept / prompt'}</span>
        <textarea
          rows={isExistingMode ? 4 : 5}
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          placeholder={
            isExistingMode
              ? "e.g. 'More ways to make tokens and sacrifice them' or 'cheaper removal'. Blank: general upgrades."
              : "Describe the deck you want. e.g. 'Superfriends with proliferate, lean into +1/+1 counters, avoid infinite combos, budget under $300.'"
          }
        />
      </label>

      {isExistingMode && (
        <label className="field field--full">
          <span>Existing decklist</span>
          <textarea
            rows={10}
            value={decklistText}
            onChange={(e) => setDecklistText(e.target.value)}
            placeholder={"Paste one card per line, e.g.\n1 Atraxa, Praetors' Voice\n1 Sol Ring\n1 Arcane Signet\n8 Forest"}
          />
        </label>
      )}

      {isExistingMode && (
        <label className="field field--full field--check">
          <input
            type="checkbox"
            checked={optimizeManaBase}
            onChange={(e) => setOptimizeManaBase(e.target.checked)}
          />
          <span>
            Optimize the mana base
            <small className="muted"> - also suggest lands to swap: tapped lands and extra basics for lands that fix your colors</small>
          </span>
        </label>
      )}

      <div className="form-actions field--full">
        <TurnstileWidget
          onTokenChange={setTurnstileToken}
          action={isExistingMode ? 'advise' : 'build'}
          resetKey={turnstileReset}
        />
        <button
          type="submit"
          className="primary"
          disabled={
            loading || waitingForCheck || !commander.trim() || (isExistingMode && !decklistText.trim())
          }
        >
          {loading && <span className="spinner" aria-hidden="true" />}
          {loading ? (isExistingMode ? 'Finding suggestions…' : 'Building deck…') : (isExistingMode ? 'Suggest changes' : 'Build deck')}
        </button>
        {!loading && waitingForCheck && (
            <p className="muted turnstile-wait" role="status">
              Checking you're human…
            </p>
          )}
      </div>
    </form>
  );
}
