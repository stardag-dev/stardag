/**
 * Helpers for parsing CDK sizing knobs from environment variables.
 *
 * The naive `Number(process.env.X ?? default)` pattern silently produces
 * `NaN` on malformed input (e.g. `STARDAG_API_CPU=1o24`); that NaN then
 * propagates into FargateTaskDefinition / Aurora capacity / desiredCount
 * without complaint, and CDK synth emits `"NaN"` strings. These helpers
 * fail loudly so a deploy-time typo doesn't render the rendered template
 * useless.
 */

export function numEnv(key: string, defaultValue: number): number {
  const raw = process.env[key];
  // Number("  ") is 0, so a whitespace-only value would silently mean 0.
  if (raw === undefined || raw.trim() === "") return defaultValue;
  const n = Number(raw);
  if (!Number.isFinite(n)) {
    throw new Error(
      `Environment variable ${key}=${JSON.stringify(raw)} is not a finite number`,
    );
  }
  return n;
}

export function intEnv(key: string, defaultValue: number): number {
  const n = numEnv(key, defaultValue);
  if (!Number.isInteger(n)) {
    throw new Error(
      `Environment variable ${key}=${process.env[key]} is not an integer`,
    );
  }
  return n;
}

/**
 * Parse a boolean knob. Accepts true/false/1/0 (case-insensitive); anything
 * else throws, so a typo like `=ture` fails the synth instead of silently
 * falling back to the default.
 */
export function boolEnv(key: string, defaultValue: boolean): boolean {
  const raw = process.env[key];
  if (raw === undefined || raw.trim() === "") return defaultValue;
  const v = raw.trim().toLowerCase();
  if (v === "true" || v === "1") return true;
  if (v === "false" || v === "0") return false;
  throw new Error(
    `Environment variable ${key}=${JSON.stringify(raw)} must be true/false/1/0`,
  );
}
