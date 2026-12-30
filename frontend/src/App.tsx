import React, { useEffect, useRef, useState } from 'react';
import AccessCodeField from './components/AccessCodeField';
import DeckAdvisor from './components/DeckAdvisor';
import DeckForm from './components/DeckForm';
import DeckResult from './components/DeckResult';
import InspirationForm from './components/InspirationForm';
import { adviseDeck, buildDeck, fetchHealth, revampDeck, fetchBannedListAndGamechangers, suggestCommanders } from './api';
import { startAdvice, withRefresh } from './advice';
import { loadSavedState, saveState, type SavedSession } from './persist';
import type {
  AdviceState,
  CommanderSuggestion,
  DeckFormMode,
  DeckFormValues,
  DeckSubstitution,
  DeckResponse,
  ExistingDeckFormValues,
  HealthStatus,
  InspirationDraft,
  MagicCard,
  SuggestCommandersPayload,
} from './types';

// Version details pasted decklists put after a card name, e.g. ManaBox's
// "1 Vandalblast (PIP) 355 *F*": finish markers (*F* foil, *E* etched, a bare * or star),
// then the set code in () or [] with an optional collector number (355, 15p, 2X2-117, 148*).
const TRAILING_FINISH_RE = /(?:\s*(?:\*[A-Za-z]{1,2}\*|[*\u2605\u2606]))+\s*$/;
const TRAILING_SET_CODE_RE = /\s*(?:\([A-Za-z0-9]{2,6}\)|\[[A-Za-z0-9]{2,6}\])\s*(?:[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)?\s*$/;
const TRAILING_COLLECTOR_NUMBER_RE = /\s+[0-9]+[A-Za-z]?\s*$/;

type DeckSession = SavedSession;

function deckIdentitySignature(deck: DeckResponse): string {
  /** Build a stable signature for the actual deck contents, ignoring version/notes/explanation metadata. */
  const library = [...deck.decklist]
    .map((card) => ({ name: card.name.trim().toLowerCase(), count: card.count || 1 }))
    .sort((a, b) => a.name.localeCompare(b.name) || a.count - b.count);
  return JSON.stringify({
    commander: deck.commander.name.trim().toLowerCase(),
    secondary_commander: deck.secondary_commander?.name?.trim().toLowerCase() || '',
    decklist: library,
  });
}

function normalizedCardKey(name: string): string {
  /** Build a stable key for matching deck cards by name regardless of case/spacing. */
  return name.trim().toLowerCase();
}

function cloneMagicCard(card: MagicCard, countOverride?: number): MagicCard {
  /** Clone a card row so local deck edits do not mutate shared response objects. */
  return {
    ...card,
    colors: card.colors ? [...card.colors] : undefined,
    color_identity: card.color_identity ? [...card.color_identity] : undefined,
    produced_mana: card.produced_mana ? [...card.produced_mana] : undefined,
    image_uris: card.image_uris ? { ...card.image_uris } : undefined,
    card_faces: card.card_faces?.map((face) => ({
      ...face,
      image_uris: face.image_uris ? { ...face.image_uris } : undefined,
    })),
    count: countOverride ?? card.count,
  };
}

function toCompactDecklistPayload(cards: MagicCard[]): MagicCard[] {
  /** Reduce deck cards to the minimal payload needed for revamp requests. */
  return cards.map((card) => ({
    name: card.name,
    count: card.count,
    category: card.category,
    // Lets the server check a budget without looking every price up again.
    price: card.price,
  }));
}

function applySubstitutionRevert(
  deck: DeckResponse,
  substitution: DeckSubstitution,
  previousLibrary: MagicCard[] | null,
): DeckResponse {
  /** Locally undo one substitution by removing added cards and restoring removed cards. */
  const cardsByKey = new Map<string, MagicCard>(
    deck.decklist.map((card) => [normalizedCardKey(card.name), cloneMagicCard(card)]),
  );
  const previousCardsByKey = new Map<string, MagicCard>(
    (previousLibrary ?? []).map((card) => [normalizedCardKey(card.name), card]),
  );

  for (const card of substitution.added) {
    const key = normalizedCardKey(card.name);
    const existing = cardsByKey.get(key);
    if (!existing) continue;
    const nextCount = (existing.count || 1) - (card.count || 1);
    if (nextCount > 0) {
      cardsByKey.set(key, cloneMagicCard(existing, nextCount));
    } else {
      cardsByKey.delete(key);
    }
  }

  for (const card of substitution.removed) {
    const key = normalizedCardKey(card.name);
    const existing = cardsByKey.get(key);
    const previousCard = previousCardsByKey.get(key);
    if (existing) {
      cardsByKey.set(key, cloneMagicCard(existing, (existing.count || 1) + (card.count || 1)));
      continue;
    }
    const baseCard = previousCard ?? card;
    cardsByKey.set(key, cloneMagicCard(baseCard, card.count || 1));
  }

  // Reverting a swap means the user wants those cards: remember them so later
  // revisions keep them (basics are excluded - their counts get rebalanced anyway).
  const restoredNames = substitution.removed
    .map((card) => card.name)
    .filter((name) => !BASIC_LAND_NAMES.has(name));
  const droppedKeys = new Set(substitution.added.map((card) => normalizedCardKey(card.name)));
  const keptCards = [
    ...(deck.plan?.kept_cards ?? []).filter((name) => !droppedKeys.has(normalizedCardKey(name))),
    ...restoredNames,
  ].filter(uniqueByCardKey);
  // ...and the cards the reverted swap had added are unwanted: later revisions must
  // not suggest them again. Restored cards are no longer "cut".
  const restoredKeys = new Set(restoredNames.map(normalizedCardKey));
  const rejectedNames = substitution.added
    .map((card) => card.name)
    .filter((name) => !BASIC_LAND_NAMES.has(name));
  const cutCards = [
    ...(deck.plan?.cut_cards ?? []).filter((name) => !restoredKeys.has(normalizedCardKey(name))),
    ...rejectedNames,
  ].filter(uniqueByCardKey);

  return {
    ...deck,
    decklist: [...cardsByKey.values()],
    substitutions: deck.substitutions.filter((candidate) => candidate !== substitution),
    plan: { strategy: '', theme_queries: [], ...deck.plan, kept_cards: keptCards, cut_cards: cutCards },
  };
}

function uniqueByCardKey(name: string, index: number, all: string[]): boolean {
  return all.findIndex((other) => normalizedCardKey(other) === normalizedCardKey(name)) === index;
}

const BASIC_LAND_NAMES = new Set(['Plains', 'Island', 'Swamp', 'Mountain', 'Forest', 'Wastes']);

function scrubDecklistCardName(rawName: string): string {
  /** Remove trailing set-code / collector-number decorations from pasted decklist entries. */
  const withoutFinish = rawName.replace(TRAILING_FINISH_RE, '');
  const withoutSet = withoutFinish.replace(TRAILING_SET_CODE_RE, '');
  // A bare collector number counts only when no set code was found ("Sol Ring 251").
  return (withoutSet === withoutFinish ? withoutSet.replace(TRAILING_COLLECTOR_NUMBER_RE, '') : withoutSet).trim();
}

function parseDecklistText(decklistText: string, commanderNames: string[]): MagicCard[] {
  /** Parse a pasted text decklist into API-ready card rows while removing the commander line. */
  const commanderKeys = commanderNames
    .map((name) => scrubDecklistCardName(name).trim().toLowerCase())
    .filter(Boolean);
  const cards: MagicCard[] = [];
  for (const rawLine of decklistText.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith('//') || line.startsWith('#')) continue;
    const match = line.match(/^([0-9]+)x?\s+(.+)$/i);
    if (!match) {
      throw new Error(`Could not parse decklist line: ${line}`);
    }
    const count = Number(match[1]);
    const name = scrubDecklistCardName(match[2].trim());
    const normalizedName = name.toLowerCase();
    const isCommanderLine = commanderKeys.some((commanderKey) => (
      normalizedName === commanderKey ||
      normalizedName.includes(commanderKey) ||
      commanderKey.includes(normalizedName)
    ));
    if (!name || isCommanderLine) continue;
    cards.push({ name, count: Number.isFinite(count) && count > 0 ? count : 1 });
  }
  if (cards.length === 0) {
    throw new Error('No deck cards were found in the supplied decklist.');
  }
  return cards;
}

export default function App(): React.ReactElement {
  /** Render the top-level deck-builder UI and coordinate build/revamp workflows. */
  // What this browser saved before a refresh or a closed tab (see persist.ts).
  const [saved] = useState(loadSavedState);
  const [newDeck, setNewDeck] = useState<DeckResponse | null>(saved.deck);
  const [previousLibraryForCurrentDeck, setPreviousLibraryForCurrentDeck] = useState<MagicCard[] | null>(
    saved.previousLibrary,
  );
  const [workflow, setWorkflow] = useState<DeckFormMode>(saved.workflow);
  const [buildFormState, setBuildFormState] = useState<Partial<ExistingDeckFormValues> | null>(saved.buildForm);
  const [existingFormState, setExistingFormState] = useState<Partial<ExistingDeckFormValues> | null>(
    saved.existingForm,
  );
  const [session, setSession] = useState<DeckSession | null>(saved.session);
  // The existing-deck tab: suggestions for a pasted deck and the cards picked from them.
  const [advice, setAdvice] = useState<AdviceState | null>(saved.advice);
  const [refreshing, setRefreshing] = useState<boolean>(false);
  const scrollToAdvice = useRef<boolean>(false);
  // Typed-but-unsubmitted form fields and change request, saved without re-rendering.
  const drafts = useRef<{ build: Partial<ExistingDeckFormValues> | null; existing: Partial<ExistingDeckFormValues> | null }>({
    build: saved.buildForm,
    existing: saved.existingForm,
  });
  const inspirationDraft = useRef<InspirationDraft | null>(saved.inspiration);
  const changeRequestDraft = useRef<string>(saved.changeRequest);
  const revampBudgetDraft = useRef<string>(saved.revampBudget);
  const selectedCutsDraft = useRef<string[]>(saved.selectedCuts);
  // The build/revision request in flight; aborted when the page is closed or reloaded.
  const inFlight = useRef<AbortController | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [revamping, setRevamping] = useState<boolean>(false);
  const [error, setError] = useState<string>('');
  const [health, setHealth] = useState<HealthStatus | null>(null);
  // Set after a revamp so the page scrolls to the replacements once the new deck renders.
  const scrollToReplacements = useRef<boolean>(false);

  useEffect(() => {
    if (!scrollToReplacements.current || !newDeck) return;
    scrollToReplacements.current = false;
    requestAnimationFrame(() => {
      // Fall back to the top of the deck when a revamp made no swaps.
      const target = document.getElementById('deck-replacements') ?? document.querySelector('.deck-result');
      target?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
    });
  }, [newDeck]);
  useEffect(() => {
    if (!scrollToAdvice.current || !advice) return;
    scrollToAdvice.current = false;
    requestAnimationFrame(() => document.querySelector('.deck-advisor')?.scrollIntoView?.({ behavior: 'smooth', block: 'start' }));
  }, [advice]);
  // Live banned / game-changer lists, sent with every build and revision. If the fetch
  // fails they stay empty and the server falls back to its bundled game-changer list.
  const [rulesLists, setRulesLists] = useState<{ banned_list: string[]; gamechangers: string[] }>({
    banned_list: [],
    gamechangers: [],
  });

  // Save the working state on every change, so a refresh or a closed tab restores it.
  const latest = useRef({ workflow, session, newDeck, previousLibraryForCurrentDeck, advice });
  latest.current = { workflow, session, newDeck, previousLibraryForCurrentDeck, advice };

  function persist(): void {
    const current = latest.current;
    saveState({
      workflow: current.workflow,
      buildForm: drafts.current.build,
      existingForm: drafts.current.existing,
      inspiration: inspirationDraft.current,
      session: current.session,
      deck: current.newDeck,
      previousLibrary: current.previousLibraryForCurrentDeck,
      changeRequest: changeRequestDraft.current,
      revampBudget: revampBudgetDraft.current,
      selectedCuts: selectedCutsDraft.current,
      advice: current.advice,
    });
  }

  useEffect(persist, [workflow, session, newDeck, previousLibraryForCurrentDeck, advice]);

  // Closing or reloading the tab cancels the request in flight; the server sees the
  // disconnect and stops the build, LLM calls included.
  useEffect(() => {
    const cancel = (): void => inFlight.current?.abort();
    window.addEventListener('pagehide', cancel);
    return () => window.removeEventListener('pagehide', cancel);
  }, []);

  function startRequest(): AbortController {
    const controller = new AbortController();
    inFlight.current = controller;
    return controller;
  }

  function finishRequest(controller: AbortController): void {
    if (inFlight.current === controller) inFlight.current = null;
  }

  function handleDraftChange(mode: DeckFormMode, values: Partial<ExistingDeckFormValues>): void {
    if (mode === 'inspiration') return;
    drafts.current[mode] = values;
    persist();
  }

  function handleInspirationDraft(draft: InspirationDraft): void {
    inspirationDraft.current = draft;
    persist();
  }

  async function handleSuggest(payload: SuggestCommandersPayload): Promise<CommanderSuggestion[] | null> {
    /** Five commanders for an idea; null (with the error shown) when the request fails. */
    setError('');
    const controller = startRequest();
    try {
      const result = await suggestCommanders({ ...payload, banned_list: rulesLists.banned_list }, { signal: controller.signal });
      return result.suggestions;
    } catch (err) {
      if (!controller.signal.aborted) setError(err instanceof Error ? err.message : String(err));
      return null;
    } finally {
      finishRequest(controller);
    }
  }

  function handleChangeRequestDraft(text: string): void {
    changeRequestDraft.current = text;
    persist();
  }

  function handleRevampBudgetDraft(text: string): void {
    revampBudgetDraft.current = text;
    persist();
  }

  function handleSelectedCutsDraft(names: string[]): void {
    selectedCutsDraft.current = names;
    persist();
  }

  function switchWorkflow(mode: DeckFormMode): void {
    /** Show the other form with whatever was last typed into it. */
    if (mode === workflow) return;
    if (mode === 'build') setBuildFormState(drafts.current.build);
    else if (mode === 'existing') setExistingFormState(drafts.current.existing);
    setWorkflow(mode);
  }

  useEffect(() => {
    fetchBannedListAndGamechangers()
      .then(setRulesLists)
      .catch(() => undefined);
    fetchHealth()
      .then(setHealth)
      .catch(() => setHealth({ status: 'unreachable', llm_enabled: false }));
  }, []);

  async function handleBuild(values: DeckFormValues): Promise<void> {
    /** Submit the standard build-from-commander workflow to the backend. */
    setLoading(true);
    setError('');
    setBuildFormState(values);
    const controller = startRequest();
    try {
      const result = await buildDeck({ ...values, ...rulesLists }, { signal: controller.signal });
      // Scroll past the form to the new deck (it has no replacements, so the deck's top).
      scrollToReplacements.current = true;
      setNewDeck(result);
      setPreviousLibraryForCurrentDeck(null);
      setSession({ mode: 'build', values });
    } catch (err) {
      if (controller.signal.aborted) return; // the page is closing
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      finishRequest(controller);
      setLoading(false);
    }
  }

  async function handleExistingDeckAction(values: ExistingDeckFormValues): Promise<void> {
    /**
     * Ask for suggestions for a pasted deck. The deck isn't changed: the player picks
     * cards to add and cut, and the copied decklist applies the picks.
     */
    setLoading(true);
    setError('');
    setExistingFormState(values);
    const controller = startRequest();
    try {
      const commanderNames = [values.commander, values.secondary_commander || ''];
      const decklist = parseDecklistText(values.decklist_text, commanderNames);
      if (!decklist.length) throw new Error("Couldn't read any cards from the decklist.");
      const request: AdviceState['request'] = {
        commander: values.commander,
        secondary_commander: values.secondary_commander,
        bracket: values.bracket,
        prompt: values.prompt,
        budget: values.budget,
      };
      const result = await adviseDeck(
        {
          ...request,
          decklist,
          optimize_mana_base: Boolean(values.optimize_mana_base),
          mode: 'full',
          ...rulesLists,
          turnstile_token: values.turnstile_token,
        },
        { signal: controller.signal },
      );
      scrollToAdvice.current = true;
      setAdvice(startAdvice(result, request));
    } catch (err) {
      if (controller.signal.aborted) return; // the page is closing
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      finishRequest(controller);
      setLoading(false);
    }
  }

  async function handleAdviceRefresh(
    mode: 'more' | 'alter',
    alteration: string,
    turnstileToken?: string,
  ): Promise<boolean> {
    /** New addition lists for the same deck; picked additions stay picked. */
    if (!advice) return false;
    setRefreshing(true);
    setError('');
    const controller = startRequest();
    try {
      const { query } = advice;
      const exclude = Array.from(new Set([...advice.shown, ...advice.pickedAdds.map((a) => a.card.name)])).slice(-400);
      const result = await adviseDeck(
        {
          ...advice.request,
          // The deck as the first answer returned it (card details included, so the
          // server doesn't look the cards up again).
          decklist: advice.base.decklist,
          mode,
          query: query.query,
          query_description: query.description,
          query_offset: mode === 'more' ? Math.min(1000, query.next_offset ?? query.offset + 10) : 0,
          alteration: mode === 'alter' ? alteration : '',
          exclude,
          ...rulesLists,
          turnstile_token: turnstileToken,
        },
        { signal: controller.signal },
      );
      setAdvice((current) => (current ? withRefresh(current, result) : current));
      return true;
    } catch (err) {
      if (!controller.signal.aborted) setError(err instanceof Error ? err.message : String(err));
      return false;
    } finally {
      finishRequest(controller);
      setRefreshing(false);
    }
  }

  async function handleFormSubmit(values: DeckFormValues | ExistingDeckFormValues): Promise<void> {
    /** Route the shared form submission to the correct workflow handler. */
    if ('decklist_text' in values) {
      await handleExistingDeckAction(values);
      return;
    }
    await handleBuild(values);
  }

  async function handleRevamp(
    changeRequest: string,
    turnstileToken?: string,
    upgradeBudget?: number,
    selectedCuts?: string[],
  ): Promise<boolean> {
    /** Revamp the currently displayed deck into the next numbered version. */
    if (!newDeck || !session) return false;
    setRevamping(true);
    setError('');
    const controller = startRequest();
    try {
      const previousDeckSignature = deckIdentitySignature(newDeck);
      const previousLibrary = newDeck.decklist.map((card) => cloneMagicCard(card));
      const basePayload = {
        commander: session.values.commander,
        secondary_commander: session.values.secondary_commander,
        bracket: session.values.bracket,
        prompt: session.values.prompt,
        ...rulesLists,
        turnstile_token: turnstileToken,
        previous_version: newDeck.version,
        previous_decklist: toCompactDecklistPayload(newDeck.decklist),
        change_request: changeRequest,
        upgrade_budget: upgradeBudget,
        selected_cuts: selectedCuts?.length ? selectedCuts : undefined,
        plan: newDeck.plan ?? undefined,
      };
      const result = await revampDeck(basePayload, { signal: controller.signal });
      scrollToReplacements.current = true;
      setNewDeck(result);
      setPreviousLibraryForCurrentDeck(previousLibrary);
      return deckIdentitySignature(result) !== previousDeckSignature;
    } catch (err) {
      if (controller.signal.aborted) return false; // the page is closing
      setError(err instanceof Error ? err.message : String(err));
      return false;
    } finally {
      finishRequest(controller);
      setRevamping(false);
    }
  }

  function handleRevertSubstitution(substitution: DeckSubstitution): void {
    /** Locally undo one displayed substitution so the user can reject a specific swap. */
    setNewDeck((currentDeck) => {
      if (!currentDeck) return currentDeck;
      return applySubstitutionRevert(currentDeck, substitution, previousLibraryForCurrentDeck);
    });
  }

  return (
    <div className="app">
      <header className="app__header">
        <div className="brand">
          <span className="brand__mark" aria-hidden="true">
            <svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round">
              <path d="M12 2 21 7v10l-9 5-9-5V7z" />
              <path d="M12 2v20M3 7l9 5 9-5" />
            </svg>
          </span>
          <div>
            <h1>MTG Commander Deck Forge</h1>
            <p className="muted">
              Commander decks built from Scryfall and EDHREC data
              {health?.llm_enabled ? `, with ${health.llm_provider || 'LLM'} guidance` : ''}.
            </p>
          </div>
        </div>
        {health?.access_code_required && <AccessCodeField />}
        {health && !health.llm_enabled && (
          <p className="warning">
            No LLM API key configured - decks will be built heuristically. Set GEMINI_API_KEY
            (or LLM_PROVIDER=openai and OPENAI_API_KEY) in backend/.env for LLM-guided builds.
          </p>
        )}
      </header>

      <main className="app__main">
        <div className="workflow-switch" role="tablist" aria-label="Deck workflow">
          <button
            type="button"
            role="tab"
            aria-selected={workflow === 'build'}
            className={workflow === 'build' ? 'workflow-switch__button workflow-switch__button--active' : 'workflow-switch__button'}
            onClick={() => switchWorkflow('build')}
          >
            Build from commander
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={workflow === 'existing'}
            className={workflow === 'existing' ? 'workflow-switch__button workflow-switch__button--active' : 'workflow-switch__button'}
            onClick={() => switchWorkflow('existing')}
          >
            Start from existing decklist
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={workflow === 'inspiration'}
            className={workflow === 'inspiration' ? 'workflow-switch__button workflow-switch__button--active' : 'workflow-switch__button'}
            onClick={() => switchWorkflow('inspiration')}
          >
            Start from inspiration
          </button>
        </div>
        {workflow === 'inspiration' ? (
          <InspirationForm
            initial={inspirationDraft.current}
            onDraftChange={handleInspirationDraft}
            onSuggest={handleSuggest}
            onBuild={(values) => void handleBuild(values)}
            loading={loading}
          />
        ) : (
          <DeckForm
            mode={workflow}
            onSubmit={handleFormSubmit}
            loading={loading}
            initial={workflow === 'build' ? buildFormState : existingFormState}
            onDraftChange={handleDraftChange}
          />
        )}
        {error && <div className="error">{error}</div>}
        {workflow === 'existing' && advice && (
          <DeckAdvisor
            advice={advice}
            onChange={(update) => setAdvice((current) => (current ? update(current) : current))}
            onRefresh={handleAdviceRefresh}
            refreshing={refreshing}
          />
        )}
        {workflow !== 'existing' && newDeck && (
          <DeckResult
            deck={newDeck}
            onRevamp={handleRevamp}
            onRevertSubstitution={handleRevertSubstitution}
            revamping={revamping}
            initialChangeRequest={changeRequestDraft.current}
            onChangeRequestDraft={handleChangeRequestDraft}
            initialRevampBudget={revampBudgetDraft.current}
            onRevampBudgetDraft={handleRevampBudgetDraft}
            initialSelectedCuts={selectedCutsDraft.current}
            onSelectedCutsDraft={handleSelectedCutsDraft}
          />
        )}
      </main>
      <footer className="app__footer">
        Card data and prices from Scryfall · Play data from EDHREC · Not affiliated with Wizards of the Coast.
      </footer>
    </div>
  );
}
