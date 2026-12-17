import React, { useEffect, useRef, useState } from 'react';
import AccessCodeField from './components/AccessCodeField';
import DeckForm from './components/DeckForm';
import DeckResult from './components/DeckResult';
import { buildDeck, fetchHealth, revampDeck, fetchBannedListAndGamechangers } from './api';
import type {
  DeckFormMode,
  DeckFormValues,
  DeckSubstitution,
  DeckResponse,
  ExistingDeckFormValues,
  HealthStatus,
  MagicCard,
} from './types';

// Version details pasted decklists put after a card name, e.g. ManaBox's
// "1 Vandalblast (PIP) 355 *F*": finish markers (*F* foil, *E* etched, a bare * or star),
// then the set code in () or [] with an optional collector number (355, 15p, 2X2-117, 148*).
const TRAILING_FINISH_RE = /(?:\s*(?:\*[A-Za-z]{1,2}\*|[*\u2605\u2606]))+\s*$/;
const TRAILING_SET_CODE_RE = /\s*(?:\([A-Za-z0-9]{2,6}\)|\[[A-Za-z0-9]{2,6}\])\s*(?:[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)?\s*$/;
const TRAILING_COLLECTOR_NUMBER_RE = /\s+[0-9]+[A-Za-z]?\s*$/;

type DeckSession =
  | { mode: 'build'; values: DeckFormValues }
  | { mode: 'existing'; values: ExistingDeckFormValues };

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
  const [newDeck, setNewDeck] = useState<DeckResponse | null>(null);
  const [previousLibraryForCurrentDeck, setPreviousLibraryForCurrentDeck] = useState<MagicCard[] | null>(null);
  const [workflow, setWorkflow] = useState<DeckFormMode>('build');
  const [buildFormState, setBuildFormState] = useState<DeckFormValues | null>(null);
  const [existingFormState, setExistingFormState] = useState<ExistingDeckFormValues | null>(null);
  const [session, setSession] = useState<DeckSession | null>(null);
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
  // Live banned / game-changer lists, sent with every build and revision. If the fetch
  // fails they stay empty and the server falls back to its bundled game-changer list.
  const [rulesLists, setRulesLists] = useState<{ banned_list: string[]; gamechangers: string[] }>({
    banned_list: [],
    gamechangers: [],
  });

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
    try {
      const result = await buildDeck({ ...values, ...rulesLists });
      setNewDeck(result);
      setPreviousLibraryForCurrentDeck(null);
      setSession({ mode: 'build', values });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }

  async function handleExistingDeckAction(values: ExistingDeckFormValues): Promise<void> {
    /** Submit a pasted decklist plus requested changes through the revamp endpoint. */
    setLoading(true);
    setError('');
    setExistingFormState(values);
    try {
      const commanderNames = [values.commander, values.secondary_commander || ''];
      const previousDecklist = parseDecklistText(values.decklist_text, commanderNames);
      const result = await revampDeck({
        commander: values.commander,
        secondary_commander: values.secondary_commander,
        bracket: values.bracket,
        prompt: values.prompt,
        ...rulesLists,
        turnstile_token: values.turnstile_token,
        previous_version: 0,
        previous_decklist: previousDecklist,
        change_request: values.prompt,
      });
      scrollToReplacements.current = true;
      setNewDeck(result);
      setPreviousLibraryForCurrentDeck(previousDecklist.map((card) => cloneMagicCard(card)));
      setSession({ mode: 'existing', values });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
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

  async function handleRevamp(changeRequest: string, turnstileToken?: string): Promise<boolean> {
    /** Revamp the currently displayed deck into the next numbered version. */
    if (!newDeck || !session) return false;
    setRevamping(true);
    setError('');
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
        plan: newDeck.plan ?? undefined,
      };
      const result = await revampDeck(basePayload);
      scrollToReplacements.current = true;
      setNewDeck(result);
      setPreviousLibraryForCurrentDeck(previousLibrary);
      return deckIdentitySignature(result) !== previousDeckSignature;
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      return false;
    } finally {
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
        <h1>MTG Commander Deck Forge</h1>
        <p className="muted">
          Powered by Scryfall and EDHREC
          {health?.llm_enabled ? `, with ${health.llm_provider || 'LLM'} guidance` : ''}.
        </p>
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
            onClick={() => setWorkflow('build')}
          >
            Build from commander
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={workflow === 'existing'}
            className={workflow === 'existing' ? 'workflow-switch__button workflow-switch__button--active' : 'workflow-switch__button'}
            onClick={() => setWorkflow('existing')}
          >
            Start from existing decklist
          </button>
        </div>
        <DeckForm
          mode={workflow}
          onSubmit={handleFormSubmit}
          loading={loading}
          initial={workflow === 'build' ? buildFormState : existingFormState}
        />
        {error && <div className="error">{error}</div>}
        {newDeck && (
          <DeckResult
            deck={newDeck}
            onRevamp={handleRevamp}
            onRevertSubstitution={handleRevertSubstitution}
            revamping={revamping}
          />
        )}
      </main>
    </div>
  );
}
