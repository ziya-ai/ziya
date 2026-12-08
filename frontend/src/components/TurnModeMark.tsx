/**
 * The research mode an answer ran at (design/research-modes.md, "Answers
 * carry their mode").
 *
 *   TurnModeMark   a pill beside "AI" on the answer where the mode changed
 *                  from the answer before.  Fixed once the answer is saved.
 *   TurnModeNote   one line above the composer, only while the last answer
 *                  (or the one streaming) ran at another mode than the next
 *                  question will: "Last answer ran at Exhaustive (that
 *                  question only). Next question: Quick take."
 *
 * Nothing in the transcript is restyled when the composer's mode changes;
 * the comparison with the next question is made in the note alone.  An
 * answer saved before modes were recorded shows neither.
 */
import React from 'react';
import { DEEP, EXHAUSTIVE } from './ResearchComposerReminder';
import type { ComposerNote, Rigor, TurnMark } from '../utils/researchMode';

const colorOf = (rigor: Rigor | undefined): string | undefined =>
  (rigor === 'deep' ? DEEP : rigor === 'exhaustive' ? EXHAUSTIVE : undefined);

export const TurnModeMark: React.FC<{ mark: TurnMark | null }> = ({ mark }) => {
  if (!mark) return null;
  const color = colorOf(mark.rigor);
  return (
    <span data-testid="turn-mode-mark" data-rigor={mark.rigor} title={mark.details} style={{
      marginLeft: 6, padding: '0 6px', borderRadius: 4, fontSize: 11, fontWeight: 'normal',
      whiteSpace: 'nowrap', cursor: 'default',
      ...(color
        ? { background: color, color: '#ffffff' }
        : { background: '#f0f0f0', color: '#262626', border: '1px solid #bfbfbf' }),
    }}>
      {mark.text}
    </span>
  );
};

export const TurnModeNote: React.FC<{ note: ComposerNote | null }> = ({ note }) => {
  if (!note) return null;
  const scope = !note.oneShot ? '' : note.live ? ' (this question only)' : ' (that question only)';
  return (
    <div data-testid="turn-mode-note" data-rigor={note.rigor} style={{
      fontSize: 11, display: 'flex', alignItems: 'center', gap: 6, padding: '0 4px 4px',
    }}>
      <span style={{
        width: 8, height: 8, borderRadius: '50%', flex: 'none',
        background: colorOf(note.rigor) ?? '#8c8c8c',
      }} />
      <span>
        {note.live ? 'This answer is running at ' : 'Last answer ran at '}
        <b>{note.name}</b>{scope}. Next question: <b>{note.next}</b>.
      </span>
    </div>
  );
};

export default TurnModeMark;
