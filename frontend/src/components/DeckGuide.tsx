import React, { useMemo, useState } from 'react';
import type { DeckResponse, MagicCard, WinCondition } from '../types';
import MagicCardItem from './MagicCard';
import { CardMentions, buildCardIndex, type CardIndex } from './CardMentions';

const STAGES = [
  { key: 'early_game', title: 'Early game', when: 'Turns 1-3' },
  { key: 'mid_game', title: 'Mid game', when: 'Turns 4-6' },
  { key: 'late_game', title: 'Late game', when: 'Turn 7+' },
] as const;

// Win conditions shown before "Show all".
const WINS_SHOWN = 6;

const WINS_HEADER = /\n*How this deck wins:\s*\n/;
// One line of the plain-text list older builds put in the explanation:
// 'Name: reason.' or 'Name: its rules text: "..."', optionally '... This deck has X to power it.'
const LEGACY_WIN_LINE = /^(.+?): (?:its rules text: "(.*)"|(.*?))(?: This deck has (.+) to power it\.)?$/;

function Paragraphs({ text, index }: { text: string; index: CardIndex }): React.ReactElement {
  return (
    <>
      {text.split(/\n+/).filter(Boolean).map((paragraph, idx) => (
        <p key={idx}>
          <CardMentions text={paragraph} index={index} />
        </p>
      ))}
    </>
  );
}

export function splitLegacyWins(explanation: string): { overview: string; wins: WinCondition[] } {
  /** Decks saved before win conditions were structured carry them as text in the explanation. */
  const [overview, list] = explanation.split(WINS_HEADER);
  if (list === undefined) return { overview: explanation, wins: [] };
  const wins = list
    .split('\n')
    .map((line) => LEGACY_WIN_LINE.exec(line.trim()))
    .filter((match): match is RegExpExecArray => match !== null)
    .map(([, card, quote = '', how = '', fuel = '']) => ({ card, how, quote, fuel }));
  return { overview: overview.trim(), wins };
}

function WinConditionCard({
  win,
  card,
  index,
}: {
  win: WinCondition;
  card?: MagicCard;
  index: CardIndex;
}): React.ReactElement {
  return (
    <li className="deck-guide__win">
      {card && (card.image_uris || card.card_faces) ? (
        <div className="deck-guide__win-art">
          <MagicCardItem card={card} />
        </div>
      ) : null}
      <div className="deck-guide__win-body">
        <h4>{win.card}</h4>
        {win.how && (
          <p>
            <CardMentions text={win.how} index={index} skip={win.card} />
          </p>
        )}
        {win.quote && (
          <blockquote className="deck-guide__quote">
            <span className="deck-guide__quote-label">Card text</span>
            {win.quote}
          </blockquote>
        )}
        {win.fuel && (
          <div className="deck-guide__fuel">
            <span className="deck-guide__fuel-label">Powered by</span>
            <ul aria-label={`What powers ${win.card}`}>
              {/* "3 sacrifice outlets, 33 creatures and creature-token makers": split before each count. */}
              {win.fuel.split(/,\s+(?=\d)/).map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </li>
  );
}

export default function DeckGuide({ deck }: { deck: DeckResponse }): React.ReactElement | null {
  /** The play guide: what the whole deck does, how it wins, a goal per stage, the opening hand. */
  const guide = deck.guide;
  const [showAllWins, setShowAllWins] = useState<boolean>(false);
  // Card names in the guide's text are highlighted and show the card on hover or tap.
  const index = useMemo(
    () =>
      buildCardIndex([
        deck.commander as MagicCard,
        ...(deck.secondary_commander ? [deck.secondary_commander as MagicCard] : []),
        ...deck.decklist,
      ]),
    [deck.commander, deck.secondary_commander, deck.decklist],
  );
  if (!guide) return null;
  // A build's explanation is the guide's overview; a revision's explanation is about the
  // changes, so the overview comes from the guide.
  const legacy = splitLegacyWins(deck.revision ? guide.overview : deck.explanation);
  const wins = guide.win_conditions?.length ? guide.win_conditions : legacy.wins;
  const cardsByName = new Map(deck.decklist.map((card) => [card.name, card]));
  return (
    <section className="deck-guide" aria-label="How to play this deck">
      <div className="deck-guide__overview">
        <h3>About this deck</h3>
        <Paragraphs text={legacy.overview} index={index} />
      </div>
      {wins.length > 0 && (
        <div className="deck-guide__wins-block">
          <h3>How this deck wins</h3>
          <ul className="deck-guide__wins" aria-label="Win conditions">
            {(showAllWins ? wins : wins.slice(0, WINS_SHOWN)).map((win) => (
              <WinConditionCard key={win.card} win={win} card={cardsByName.get(win.card)} index={index} />
            ))}
          </ul>
          {wins.length > WINS_SHOWN && (
            <button type="button" className="deck-guide__more" onClick={() => setShowAllWins(!showAllWins)}>
              {showAllWins ? 'Show fewer' : `Show all ${wins.length} win conditions`}
            </button>
          )}
        </div>
      )}
      <h3>How to play it</h3>
      <div className="deck-guide__stages">
        {STAGES.map((stage) => (
          <div className="deck-guide__stage" key={stage.key}>
            <p className="deck-guide__when">{stage.when}</p>
            <h4>{stage.title}</h4>
            <Paragraphs text={guide[stage.key]} index={index} />
          </div>
        ))}
      </div>
      <div className="deck-guide__hand">
        <h4>Your opening hand</h4>
        <Paragraphs text={guide.opening_hand} index={index} />
      </div>
    </section>
  );
}
