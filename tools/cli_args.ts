/** Parsed command line: positional arguments in `_`, flags by name. */
export interface CliArgs {
  _: string[]
  /** A value flag holds its value (undefined if it was last); any other flag is `true`. */
  [flag: string]: string | boolean | string[] | undefined
}

/** Parse `--flag value` for the listed value flags and `--flag` as `true` for all others. */
export function parseCliArgs(argv: string[], valueFlags: readonly string[]): CliArgs {
  const parsed: CliArgs = { _: [] }
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i]
    if (!arg.startsWith("--")) {
      parsed._.push(arg)
      continue
    }
    const key = arg.slice(2)
    parsed[key] = valueFlags.includes(key) ? argv[++i] : true
  }
  return parsed
}
