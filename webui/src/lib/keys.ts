/** Equal labels may repeat in a document. Distinguish only those occurrences. */
export function keyedValues<T>(values: T[], label: (value: T) => string = String) {
  const counts = new Map<string, number>()
  return values.map(value => {
    const text = label(value)
    const occurrence = counts.get(text) ?? 0
    counts.set(text, occurrence + 1)
    return { value, key: JSON.stringify([text, occurrence]) }
  })
}
