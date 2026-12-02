/**
 * Editor for the sidebar recency filter's custom range.
 *
 * Two choices: which time is tested (last activity, lifetime, first
 * activity) and what it is tested against (the last N units, or two
 * dates).  The draft lives here and reaches the sidebar only through
 * onApply, so closing the popover discards it.  Apply is enabled by the
 * same resolver the filter uses (resolveCustomRange), so the editor cannot
 * hand back a range the filter would ignore.
 */
import React, { useEffect, useState } from 'react';
import Popover from '@mui/material/Popover';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import TextField from '@mui/material/TextField';
import MenuItem from '@mui/material/MenuItem';
import ToggleButton from '@mui/material/ToggleButton';
import ToggleButtonGroup from '@mui/material/ToggleButtonGroup';
import Typography from '@mui/material/Typography';
import {
  DEFAULT_CUSTOM_RECENCY, RECENCY_BASES, RECENCY_BASIS_LABELS, RECENCY_UNITS, resolveCustomRange,
} from '../utils/chatTreeRecency';
import type { CustomRecency, RecencyUnit } from '../utils/chatTreeRecency';

interface RecencyCustomPopoverProps {
  /** The toolbar button; the popover is open while this is set. */
  anchorEl: HTMLElement | null;
  /** The range currently applied, used as the starting draft. */
  initial: CustomRecency | null;
  onApply: (custom: CustomRecency) => void;
  onClose: () => void;
}

const toggleSx = { textTransform: 'none', py: 0.25, fontSize: 12 } as const;
const rowSx = { display: 'flex', alignItems: 'center', gap: 1, mb: 1 } as const;

const RecencyCustomPopover: React.FC<RecencyCustomPopoverProps> = ({ anchorEl, initial, onApply, onClose }) => {
  const open = Boolean(anchorEl);
  const [draft, setDraft] = useState<CustomRecency>(initial ?? DEFAULT_CUSTOM_RECENCY);

  // Each opening starts from what is applied, not from an abandoned draft.
  useEffect(() => {
    if (open) setDraft(initial ?? DEFAULT_CUSTOM_RECENCY);
  }, [open]); // eslint-disable-line react-hooks/exhaustive-deps

  const set = (patch: Partial<CustomRecency>) => setDraft(d => ({ ...d, ...patch }));
  const range = resolveCustomRange(draft, Date.now());

  return (
    <Popover
      open={open}
      anchorEl={anchorEl}
      onClose={onClose}
      anchorOrigin={{ vertical: 'bottom', horizontal: 'left' }}
    >
      <Box
        component="form"
        data-testid="recency-custom-popover"
        onSubmit={(e: React.FormEvent) => { e.preventDefault(); if (range) onApply(draft); }}
        sx={{ p: 1.5, width: 300 }}
      >
        <Typography variant="caption" color="text.secondary">Show conversations whose</Typography>
        <ToggleButtonGroup
          exclusive fullWidth size="small" sx={{ mb: 1.5 }}
          value={draft.basis}
          onChange={(_e, v) => { if (v) set({ basis: v }); }}
        >
          {RECENCY_BASES.map(b => (
            <ToggleButton key={b} value={b} data-testid={`recency-basis-${b}`} sx={toggleSx}>
              {RECENCY_BASIS_LABELS[b]}
            </ToggleButton>
          ))}
        </ToggleButtonGroup>

        <Typography variant="caption" color="text.secondary">falls</Typography>
        <ToggleButtonGroup
          exclusive fullWidth size="small" sx={{ mb: 1.5 }}
          value={draft.mode}
          onChange={(_e, v) => { if (v) set({ mode: v }); }}
        >
          <ToggleButton value="relative" data-testid="recency-mode-relative" sx={toggleSx}>In the last…</ToggleButton>
          <ToggleButton value="absolute" data-testid="recency-mode-absolute" sx={toggleSx}>Between</ToggleButton>
        </ToggleButtonGroup>

        {draft.mode === 'relative' ? (
          <Box sx={rowSx}>
            <TextField
              size="small" type="number" autoFocus
              value={draft.amount || ''}
              onChange={(e) => set({ amount: Number(e.target.value) })}
              inputProps={{ min: 1, step: 1, 'aria-label': 'Amount', 'data-testid': 'recency-amount' }}
              sx={{ width: 90 }}
            />
            <TextField
              select size="small"
              value={draft.unit}
              onChange={(e) => set({ unit: e.target.value as RecencyUnit })}
              inputProps={{ 'aria-label': 'Unit' }}
              sx={{ flex: 1 }}
            >
              {RECENCY_UNITS.map(u => <MenuItem key={u} value={u}>{u}</MenuItem>)}
            </TextField>
          </Box>
        ) : (
          <>
            <Box sx={rowSx}>
              <Typography variant="caption" color="text.secondary" sx={{ width: 36 }}>From</Typography>
              <TextField
                size="small" type="date"
                value={draft.from}
                onChange={(e) => set({ from: e.target.value })}
                inputProps={{ 'aria-label': 'From', 'data-testid': 'recency-from' }}
                sx={{ flex: 1 }}
              />
            </Box>
            <Box sx={rowSx}>
              <Typography variant="caption" color="text.secondary" sx={{ width: 36 }}>To</Typography>
              <TextField
                size="small" type="date"
                value={draft.to}
                onChange={(e) => set({ to: e.target.value })}
                inputProps={{ 'aria-label': 'To', 'data-testid': 'recency-to' }}
                sx={{ flex: 1 }}
              />
            </Box>
            <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mb: 1 }}>
              Leave "To" empty for everything since "From".
            </Typography>
          </>
        )}

        {draft.basis === 'during' && (
          <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mb: 1 }}>
            Lifetime matches a conversation that was started before the range ended and last
            written after it began. It may have had no activity inside the range.
          </Typography>
        )}

        <Box sx={{ display: 'flex', justifyContent: 'flex-end', gap: 1 }}>
          <Button size="small" onClick={onClose} sx={{ textTransform: 'none' }}>Cancel</Button>
          <Button
            size="small" type="submit" variant="contained" disabled={!range}
            data-testid="recency-custom-apply" sx={{ textTransform: 'none' }}
          >
            Apply
          </Button>
        </Box>
      </Box>
    </Popover>
  );
};

export default RecencyCustomPopover;
