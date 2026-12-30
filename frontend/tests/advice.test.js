import { describe, it, expect } from 'vitest';
import {
  CUT_COUNT,
  addedCost,
  advisedDeckText,
  finalDecklist,
  gamechangerCount,
  startAdvice,
  toggleAdd,
  toggleCut,
  toggleManaAdd,
  toggleManaCut,
  visibleCuts,
  withRefresh,
} from '../src/advice';

function card(name, extra = {}) {
  return { name, count: 1, type_line: 'Creature', price: '2.00', ...extra };
}

function item(name, source = 'ai', extra = {}) {
  return { card: card(name, extra), reason: '', source, played: '', game_changer: false };
}

function base(overrides = {}) {
  return {
    mode: 'full',
    commander: card('Tatyova, Benthic Druid'),
    secondary_commander: null,
    bracket: 3,
    decklist: [
      ...Array.from({ length: 58 }, (_, i) => card(`Spell ${i}`)),
      card('Forest', { count: 20, type_line: 'Basic Land - Forest' }),
      card('Island', { count: 19, type_line: 'Basic Land - Island' }),
      card('Simic Guildgate', { type_line: 'Land - Gate' }),
      card('Mana Crypt', { type_line: 'Artifact' }),
    ],
    summary: '',
    query: { query: 'o:landfall', full_query: '', description: '', offset: 0, total: 30, next_offset: 10, status: 'ok', message: '' },
    scryfall_adds: Array.from({ length: 10 }, (_, i) => item(`Search ${i}`, 'scryfall')),
    ai_adds: Array.from({ length: 10 }, (_, i) => item(`Pick ${i}`)),
    cuts: Array.from({ length: 40 }, (_, i) => item(`Spell ${i}`)),
    mana_cuts: [
      item('Simic Guildgate', 'mana', { type_line: 'Land - Gate' }),
      item('Forest', 'mana', { count: 3, type_line: 'Basic Land - Forest' }),
    ],
    mana_adds: [item('Breeding Pool', 'mana', { type_line: 'Land' }), item('Hinterland Harbor', 'mana', { type_line: 'Land' })],
    notes: [],
    deck_gamechangers: ['Mana Crypt'],
    gamechanger_limit: 3,
    ...overrides,
  };
}

const REQUEST = { commander: 'Tatyova, Benthic Druid', bracket: 3, prompt: 'landfall', budget: 50 };

describe('existing-deck suggestions', () => {
  it('shows 20 cuts, then one more for each picked addition beyond 20', () => {
    let state = startAdvice(base(), REQUEST);
    expect(visibleCuts(state)).toHaveLength(CUT_COUNT);
    for (const add of [...base().scryfall_adds, ...base().ai_adds]) state = toggleAdd(state, add);
    expect(visibleCuts(state)).toHaveLength(20);
    state = withRefresh(state, { ...base(), scryfall_adds: [item('Search 99', 'scryfall')], ai_adds: [item('Pick 99')] });
    state = toggleAdd(state, item('Search 99', 'scryfall'));
    expect(state.pickedAdds).toHaveLength(21);
    expect(visibleCuts(state)).toHaveLength(21);
    expect(visibleCuts(state)[20].card.name).toBe('Spell 20');
  });

  it('keeps a picked cut listed when the list shrinks again', () => {
    let state = startAdvice(base(), REQUEST);
    for (let i = 0; i < 22; i += 1) state = toggleAdd(state, item(`Extra ${i}`));
    state = toggleCut(state, 'Spell 21');
    for (let i = 0; i < 22; i += 1) state = toggleAdd(state, item(`Extra ${i}`)); // unpick all
    expect(visibleCuts(state).map((c) => c.card.name)).toContain('Spell 21');
    expect(visibleCuts(state)).toHaveLength(21);
  });

  it('refreshes keep picked additions and remember every card shown', () => {
    let state = startAdvice(base(), REQUEST);
    state = toggleAdd(state, base().ai_adds[0]);
    state = withRefresh(state, {
      ...base(),
      // The server may return a picked card again; it isn't listed twice.
      scryfall_adds: [item('Pick 0', 'scryfall'), item('New Search', 'scryfall')],
      ai_adds: [item('New Pick')],
      query: { ...base().query, offset: 10, next_offset: 20 },
    });
    expect(state.pickedAdds.map((a) => a.card.name)).toEqual(['Pick 0']);
    expect(state.scryfallAdds.map((a) => a.card.name)).toEqual(['New Search']);
    expect(state.shown).toEqual(expect.arrayContaining(['Search 0', 'Pick 9', 'New Search', 'New Pick']));
    expect(state.query.offset).toBe(10);
    // The first answer's deck and cuts stay.
    expect(state.base.cuts).toHaveLength(40);
  });

  it('applies picks to the final deck and the copied text', () => {
    let state = startAdvice(base(), REQUEST);
    state = toggleAdd(state, base().scryfall_adds[0]);
    state = toggleCut(state, 'Spell 0');
    state = toggleManaCut(state, 'Forest');
    state = toggleManaCut(state, 'Simic Guildgate');
    state = toggleManaAdd(state, 'Breeding Pool');
    state = toggleManaAdd(state, 'Hinterland Harbor');
    const deck = finalDecklist(state);
    const names = deck.map((c) => c.name);
    expect(names).toContain('Search 0');
    expect(names).not.toContain('Spell 0');
    expect(names).not.toContain('Simic Guildgate');
    expect(deck.find((c) => c.name === 'Forest').count).toBe(17);
    expect(deck.reduce((sum, c) => sum + c.count, 0)).toBe(97); // 99 + 3 adds - 5 cuts
    const text = advisedDeckText(state);
    expect(text.startsWith('// COMMANDER\n1 Tatyova, Benthic Druid\n\n')).toBe(true);
    expect(text).toContain('17 Forest');
    expect(text).toContain('1 Breeding Pool');
    expect(addedCost(state)).toBeCloseTo(6);
  });

  it('counts Game Changers in the resulting deck', () => {
    let state = startAdvice(base(), REQUEST);
    expect(gamechangerCount(state)).toBe(1);
    state = toggleAdd(state, { ...item('Cyclonic Rift'), game_changer: true });
    expect(gamechangerCount(state)).toBe(2);
    state = toggleCut(state, 'Mana Crypt');
    expect(gamechangerCount(state)).toBe(1);
  });
});
