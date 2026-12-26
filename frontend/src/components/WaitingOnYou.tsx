/**
 * The chat list's one way of saying "this is waiting on you".
 *
 * Two parts, used by conversation rows and collapsed folders alike:
 *   - WaitingMark: an amber disc whose glyph says why (tool approval,
 *     context-window choice, diffs to apply, a task's question).  Always
 *     drawn: on a row in the left column where the checks are, on a
 *     collapsed folder with its other rollup marks.
 *   - WaitingChip: the words "Waiting on you".  Drawn only when the title
 *     leaves room for it (roomyWrapSx / roomyTitleSx): it never costs the
 *     title a character.
 */
import React from 'react';
import Box from '@mui/material/Box';
import Tooltip from '@mui/material/Tooltip';
import Typography from '@mui/material/Typography';
import CheckIcon from '@mui/icons-material/Check';
import PauseIcon from '@mui/icons-material/Pause';
import QuestionAnswerIcon from '@mui/icons-material/QuestionAnswer';
import VpnKeyIcon from '@mui/icons-material/VpnKey';
import { RUN_STATUS_FILL, RUN_STATUS_CHIP_TEXT } from './TaskCard/runStatusVocabulary';
import type { WaitReason } from '../utils/chatTreeFolderBadge';

const ICON: Record<WaitReason, React.ElementType> = {
  consent: VpnKeyIcon,
  context: PauseIcon,
  apply: CheckIcon,
  question: QuestionAnswerIcon,
};

export const WAIT_HINT: Record<WaitReason, string> = {
  consent: 'Held: a tool call is waiting for your approval. Open it to answer.',
  context: "Held: this turn did not fit in the model's context window. Open it to choose what to keep.",
  apply: 'Waiting for you to apply its diffs.',
  question: 'A task is waiting for your answer before it continues.',
};

/** Run statuses the mark and chip stand for, so RunStatusGears omits them. */
export const ASK_STATUSES: ReadonlyArray<string> = ['awaiting_input'];

interface MarkProps {
  reason: WaitReason;
  compact?: boolean;
  /** Folder rollup: how many conversations inside wait for this reason.
   *  Shown from 2 upward. */
  count?: number;
  testId?: string;
  sx?: Record<string, unknown>;
}

export const WaitingMark: React.FC<MarkProps> = ({ reason, compact = false, count, testId = 'waiting-mark', sx }) => {
  const Icon = ICON[reason];
  const size = compact ? 12 : 14;
  const hint = count !== undefined ? `${count} inside. ${WAIT_HINT[reason]}` : WAIT_HINT[reason];
  return (
    <Tooltip title={hint}>
      <Box component="span" sx={{ display: 'inline-flex', alignItems: 'center', gap: '2px', flexShrink: 0, ...sx }}>
        {/* Static: a spinning glyph is how a user decides to keep waiting. */}
        <Box role="status" data-testid={testId} data-reason={reason} aria-label="Waiting on you"
          sx={{ display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
            width: size, height: size, borderRadius: '50%', flexShrink: 0,
            bgcolor: RUN_STATUS_FILL.awaiting_input, color: RUN_STATUS_CHIP_TEXT.awaiting_input }}>
          <Icon sx={{ fontSize: size - 3 }} />
        </Box>
        {count !== undefined && count > 1 && (
          <span style={{ fontSize: 10, fontWeight: 600 }}>{count}</span>
        )}
      </Box>
    </Tooltip>
  );
};

interface ChipProps {
  compact?: boolean;
  /** Folder rollup: conversations waiting inside.  Shown from 2 upward. */
  count?: number;
}

/** The words.  The mark beside it carries the status for assistive tech. */
export const WaitingChip: React.FC<ChipProps> = ({ compact = false, count }) => {
  const text = compact ? 'Waiting' : 'Waiting on you';
  return (
    <Box data-testid="waiting-chip" aria-hidden="true"
      sx={{ display: 'inline-flex', alignItems: 'center', flex: 'none', ml: 0.75, px: 0.75, py: 0.125,
        borderRadius: '10px',
        bgcolor: RUN_STATUS_FILL.awaiting_input, color: RUN_STATUS_CHIP_TEXT.awaiting_input }}>
      <Typography variant="caption"
        sx={{ fontSize: '11px', lineHeight: 1.4, fontWeight: 700, color: 'inherit', whiteSpace: 'nowrap' }}>
        {count !== undefined && count > 1 ? `${count} × ${text}` : text}
      </Typography>
    </Box>
  );
};

/** Height of the title's one line, and of the box it shares with the chip. */
export const TITLE_LINE_PX = 20;

/**
 * The box that holds a row's title and, when one is due, the chip.
 *
 * With a chip the box wraps and is one line tall: the chip fits on the
 * title's line only if the whole title and the whole chip fit together,
 * and otherwise wraps to a second line that is clipped.  Without a chip
 * the box lays the title out exactly as it was before the box existed.
 */
export function roomyWrapSx(hasChip: boolean): Record<string, unknown> {
  return hasChip
    ? { flex: 1, minWidth: 0, display: 'flex', flexWrap: 'wrap', alignItems: 'center',
        overflow: 'hidden', height: TITLE_LINE_PX }
    : { flex: 1, minWidth: 0, display: 'flex' };
}

/** The title inside that box.  With a chip its natural width decides the
 *  wrap, so it is sized from its content and fixed to the box's line. */
export function roomyTitleSx(hasChip: boolean): Record<string, unknown> {
  return hasChip
    ? { flex: '1 1 auto', maxWidth: '100%', lineHeight: `${TITLE_LINE_PX}px` }
    : { flex: 1 };
}
