type Choice = readonly [string, string]

/** Task-oriented shortcuts share the same server filters as the full selector. */
export function ManagementFilters({ choices, filter, onFilter, total, query, onClear, resultsPending = false }: {
  choices: readonly Choice[]; filter: string; onFilter: (filter: string) => void
  resultsPending?: boolean; total: number; query: string; onClear: () => void
}) {
  return <div className="management-filterbar">
    <fieldset className="management-filters" aria-label="快捷筛选">{choices.map(([value, label]) =>
      <button type="button" key={value} aria-pressed={filter === value} onClick={() => onFilter(value)}>{label}</button>)}</fieldset>
    <div className="management-results">{!resultsPending && <output aria-live="polite">{query || filter ? "筛选结果" : "全部事项"} {total.toLocaleString()} 项</output>}{(query || filter) && <button type="button" onClick={onClear}>清除筛选</button>}</div>
  </div>
}
