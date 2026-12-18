/**
 * "Now" for the pages, and how fast it runs.
 *
 * Live this is the computer's clock at normal speed, and nothing changes.
 * The demo calls useDemo() with demo.json, after which time runs `speed`
 * times faster: with the 60 s sensors and speed 60, a new reading arrives
 * about every second, and every poll is that much shorter to match.
 *
 * The demo's clock: its loop of length L is played `speed` times over per
 * L of real time, so
 *
 *     cycleStart = loop start + floor((wall - loop start) / L) * L
 *     now        = cycleStart + ((wall - loop start) * speed) mod L
 *
 * Everyone sees the same moment, the data never jumps (a multiple of L
 * apart is the same point of the loop), and the date shown stays within one
 * loop length of the real date. The price: about every L / speed (11 hours
 * for 4 weeks at 60x) the date shown jumps back by L. The simulation forgets
 * automation toggles made "after" the new now when it does (simulate.forgetAfter).
 */

let rate = 1;
let source = () => Date.now();

/** The current time in ms, as the data sees it. */
export const now = () => source();

/** How many times faster than real time the clock runs (1 live). */
export const speed = () => rate;

/**
 * Real milliseconds between polls for something meant to update every `ms`
 * of data time; never below `min`. Live: `ms` unchanged.
 */
export const wallMs = (ms, min = 1000) => (rate === 1 ? ms : Math.max(min, Math.round(ms / rate)));

/** Switch to the demo's clock (demo.json: loop, speed). */
export function useDemo(info) {
  const factor = Number(info && info.speed);
  if (!info || !info.loop || !(factor > 1)) return;
  rate = factor;
  const start = info.loop.start_ms;
  const length = info.loop.length_sec * 1000;
  source = () => {
    const relative = Date.now() - start;
    const cycleStart = start + Math.floor(relative / length) * length;
    return cycleStart + (((relative * factor) % length) + length) % length;
  };
}
