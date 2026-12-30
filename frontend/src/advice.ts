import { buildDeckText } from './components/DeckResult';
import type { AdviceCard, AdviceState, AdviseDeckResponse, DeckResponse, MagicCard } from './types';

/**
 * The existing-deck tab's rules: the deck is never changed on the server. The player picks
 * cards to add and cut from the suggestion lists; the preview, stats and copied decklist
 * apply those picks to the deck they pasted.
 */

/** Cuts shown at first; one more appears for each picked addition beyond this. */
export const CUT_COUNT = 20;

export function startAdvice(
  base: AdviseDeckResponse,
  request: AdviceState['request'],
): AdviceState {
  /** Fresh state for a new "full" answer: nothing picked yet. */
  return {
    base,
    request,
    scryfallAdds: base.scryfall_adds,
    aiAdds: base.ai_adds,
    query: base.query,
    shown: [...base.scryfall_adds, ...base.ai_adds].map((a) => a.card.name),
    pickedAdds: [],
    pickedCuts: [],
    pickedManaCuts: [],
    pickedManaAdds: [],
  };
}

export function withRefresh(state: AdviceState, answer: AdviseDeckResponse): AdviceState {
  /**
   * A "more" or "alter" answer replaces the addition lists; picked additions stay picked
   * (and visible), and every card shown so far is remembered so the next refresh skips it.
   */
  const picked = new Set(state.pickedAdds.map((a) => a.card.name));
  const fresh = (list: AdviceCard[]) => list.filter((a) => !picked.has(a.card.name));
  const scryfallAdds = fresh(answer.scryfall_adds);
  const aiAdds = fresh(answer.ai_adds);
  return {
    ...state,
    scryfallAdds,
    aiAdds,
    query: answer.query,
    shown: Array.from(new Set([...state.shown, ...[...scryfallAdds, ...aiAdds].map((a) => a.card.name)])),
  };
}

export function toggleAdd(state: AdviceState, add: AdviceCard): AdviceState {
  const on = state.pickedAdds.some((a) => a.card.name === add.card.name);
  return {
    ...state,
    pickedAdds: on ? state.pickedAdds.filter((a) => a.card.name !== add.card.name) : [...state.pickedAdds, add],
  };
}

function toggleName(list: string[], name: string): string[] {
  return list.includes(name) ? list.filter((n) => n !== name) : [...list, name];
}

export function toggleCut(state: AdviceState, name: string): AdviceState {
  return { ...state, pickedCuts: toggleName(state.pickedCuts, name) };
}

export function toggleManaCut(state: AdviceState, name: string): AdviceState {
  return { ...state, pickedManaCuts: toggleName(state.pickedManaCuts, name) };
}

export function toggleManaAdd(state: AdviceState, name: string): AdviceState {
  return { ...state, pickedManaAdds: toggleName(state.pickedManaAdds, name) };
}

export function visibleCuts(state: AdviceState): AdviceCard[] {
  /**
   * The first CUT_COUNT ranked cuts, plus one more per picked addition beyond CUT_COUNT so
   * there is always room to make. A picked cut stays listed even if the list shrinks.
   */
  const room = Math.max(CUT_COUNT, state.pickedAdds.length);
  const shown = state.base.cuts.slice(0, room);
  const extra = state.base.cuts.slice(room).filter((c) => state.pickedCuts.includes(c.card.name));
  return [...shown, ...extra];
}

export function expectedDeckSize(state: AdviceState): number {
  return state.base.secondary_commander ? 98 : 99;
}

export function finalDecklist(state: AdviceState): MagicCard[] {
  /** The pasted deck with the picked cuts taken out and the picked additions put in. */
  const counts = new Map<string, MagicCard>();
  for (const card of state.base.decklist) counts.set(card.name, { ...card });
  const remove = (cut: AdviceCard) => {
    const card = counts.get(cut.card.name);
    if (!card) return;
    const left = (card.count || 1) - (cut.card.count || 1);
    if (left > 0) counts.set(card.name, { ...card, count: left });
    else counts.delete(card.name);
  };
  state.base.cuts.filter((c) => state.pickedCuts.includes(c.card.name)).forEach(remove);
  state.base.mana_cuts.filter((c) => state.pickedManaCuts.includes(c.card.name)).forEach(remove);
  const adds = [
    ...state.pickedAdds,
    ...state.base.mana_adds.filter((a) => state.pickedManaAdds.includes(a.card.name)),
  ];
  for (const add of adds) {
    const card = counts.get(add.card.name);
    counts.set(add.card.name, card ? { ...card, count: (card.count || 1) + 1 } : { ...add.card, count: 1 });
  }
  return Array.from(counts.values());
}

export function deckSize(cards: MagicCard[]): number {
  return cards.reduce((sum, card) => sum + (card.count || 1), 0);
}

export function asDeck(state: AdviceState, decklist: MagicCard[]): DeckResponse {
  /** The result shaped like a built deck, for the stats panel and the copied text. */
  const { base } = state;
  return {
    version: 0,
    commander: base.commander,
    secondary_commander: base.secondary_commander ?? undefined,
    bracket: base.bracket,
    bracket_description: '',
    prompt: state.request.prompt,
    decklist,
    explanation: '',
    notes: [],
    substitutions: [],
    source: 'llm',
  };
}

export function advisedDeckText(state: AdviceState): string {
  /** The decklist to copy: the pasted deck with every pick applied. */
  return buildDeckText(asDeck(state, finalDecklist(state)));
}

export function addedCost(state: AdviceState): number {
  /** What the picked additions cost (one copy each), lands included. */
  const lands = state.base.mana_adds.filter((a) => state.pickedManaAdds.includes(a.card.name));
  return [...state.pickedAdds, ...lands].reduce((sum, a) => {
    const price = Number.parseFloat(a.card.price ?? '');
    return sum + (Number.isFinite(price) ? price : 0);
  }, 0);
}

export function gamechangerCount(state: AdviceState): number {
  /** Game Changers in the resulting deck. */
  const cut = new Set([...state.pickedCuts, ...state.pickedManaCuts]);
  const kept = state.base.deck_gamechangers.filter((name) => !cut.has(name)).length;
  return kept + state.pickedAdds.filter((a) => a.game_changer).length;
}
