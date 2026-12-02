import React from 'react';

/**
 * Sidebar marker for a conversation the model started with chat_spawn
 * (`spawnedBy` on the record).  Distinct from ForkGlyph (a fork the user
 * made) and from the ⛓ of a handoff continuation: a spawned child's
 * lineageKind is 'fork' or 'handoff' depending only on its parent's size,
 * so neither of those says how the row came to exist.
 *
 * Inline SVG in currentColor, sized in em, like ForkGlyph.
 */
export interface SpawnGlyphProps {
  title?: string;
  style?: React.CSSProperties;
}

const SpawnGlyph: React.FC<SpawnGlyphProps> = ({
  title = 'Started by the model from its parent conversation', style,
}) => (
  <span
    title={title}
    data-testid="spawn-glyph"
    style={{ marginRight: 4, opacity: 0.85, display: 'inline-flex', verticalAlign: '-0.125em', ...style }}
  >
    <svg
      width="1em" height="1em" viewBox="0 0 16 16"
      fill="none" stroke="currentColor" strokeWidth={1.4}
      strokeLinecap="round" strokeLinejoin="round"
      aria-hidden="true" focusable="false"
    >
      {/* Sprout: a stem with a lower-left and an upper-right leaf. */}
      <path d="M8 14.5V7" />
      <path d="M8 10C8 7.5 6 6 2.5 6c0 2.5 2 4 5.5 4Z" />
      <path d="M8 7c0-2.8 2-4.5 5.5-4.5C13.5 5.3 11.5 7 8 7Z" />
    </svg>
  </span>
);

export default SpawnGlyph;
