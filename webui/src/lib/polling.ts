/** Active work refreshes quickly; idle work and repeated failures back off. */
export function pollDelay(active: boolean, failures = 0): number {
  return Math.min(60000, (active ? 5000 : 15000) * 2 ** Math.min(failures, 3))
}
