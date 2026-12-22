export type LayoutDirection = "TB" | "LR";

export type PositionCache = Record<
  LayoutDirection,
  Map<string, { x: number; y: number }>
>;

export function createPositionCache(): PositionCache {
  return { TB: new Map(), LR: new Map() };
}

// Margin around the graph when fitting it to the viewport, per side. React
// Flow 13 reads a bare number as pixels (12 read it as a fraction of the
// content), so the old `0.2` would now be no margin at all; 8.33% per side
// is what 0.2 used to give.
export const FIT_VIEW_PADDING = "8.33%";

export const MAX_LABEL_CHARS = 20;

export function truncateLabel(label: string): string {
  return label.length > MAX_LABEL_CHARS ? `${label.slice(0, MAX_LABEL_CHARS)}…` : label;
}
