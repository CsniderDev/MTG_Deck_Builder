import React from 'react';
import type { DeckResponse } from '../types';

const STAGES = [
  { key: 'early_game', title: 'Early game', when: 'Turns 1-3' },
  { key: 'mid_game', title: 'Mid game', when: 'Turns 4-6' },
  { key: 'late_game', title: 'Late game', when: 'Turn 7+' },
] as const;

function Paragraphs({ text }: { text: string }): React.ReactElement {
  return (
    <>
      {text.split(/\n+/).filter(Boolean).map((paragraph, idx) => (
        <p key={idx}>{paragraph}</p>
      ))}
    </>
  );
}

export default function DeckGuide({ deck }: { deck: DeckResponse }): React.ReactElement | null {
  /** The play guide: what the whole deck does, a goal per stage of the game, and the opening hand. */
  const guide = deck.guide;
  if (!guide) return null;
  // A build's explanation is the guide's overview plus the checked win conditions; a
  // revision's explanation is about the changes, so the overview comes from the guide.
  const overview = deck.revision ? guide.overview : deck.explanation;
  return (
    <section className="deck-guide" aria-label="How to play this deck">
      <div className="deck-guide__overview">
        <h3>About this deck</h3>
        <Paragraphs text={overview} />
      </div>
      <h3>How to play it</h3>
      <div className="deck-guide__stages">
        {STAGES.map((stage) => (
          <div className="deck-guide__stage" key={stage.key}>
            <p className="deck-guide__when">{stage.when}</p>
            <h4>{stage.title}</h4>
            <p>{guide[stage.key]}</p>
          </div>
        ))}
      </div>
      <div className="deck-guide__hand">
        <h4>Your opening hand</h4>
        <p>{guide.opening_hand}</p>
      </div>
    </section>
  );
}
