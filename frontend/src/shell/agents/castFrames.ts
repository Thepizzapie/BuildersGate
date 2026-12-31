/* How many frames each of the floor cast's animation strips has. The count is
 * a property of the installed picture: change it only with the strip.
 *
 * The renderer reads it for two things that have to agree: the
 * background-size that lays the strip across the sprite box, and the
 * steps() count that walks it. Getting them from one number is what
 * stops a strip being stepped through at the wrong width. */
export const CAST_FRAMES: Record<string, Record<string, number>> = {
  art: { idle: 16, sitting: 16, walk: 16, working: 16, handoff: 4 },
  audio: { idle: 16, sitting: 16, walk: 16, working: 16, handoff: 4 },
  narrative: { idle: 16, sitting: 16, walk: 16, working: 16, handoff: 4 },
  gameplay: { idle: 16, sitting: 16, walk: 16, working: 16, handoff: 4 },
  qa: { idle: 16, sitting: 16, walk: 16, working: 16, handoff: 4 },
  cinematic: { idle: 16, sitting: 16, walk: 16, working: 16, handoff: 4 },
  tech: { idle: 16, sitting: 16, walk: 16, working: 16, handoff: 4 },
  director: { idle: 16, sitting: 16, walk: 16, working: 16, handoff: 4 },
  generic: { idle: 16, sitting: 16, walk: 16, working: 16, handoff: 4 },
};

/** How many frames <seat>'s <anim> strip has.
 *
 *  ONE for an unknown seat rather than zero: a project can invent a
 *  seat, it falls back to the `generic` drawing, and a zero here would
 *  divide the sprite box by nothing. */
export function castFrames(seat: string, anim: string): number {
  return CAST_FRAMES[seat]?.[anim] ?? 1;
}
