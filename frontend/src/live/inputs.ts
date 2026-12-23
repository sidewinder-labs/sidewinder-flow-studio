/**
 * Which connected node is df, df2, df3: the order they were connected in,
 * stored on each connection (data.order). Connections from before it was
 * stored come first, by id. The same rule as the backend's parents_of
 * (backend/app/engine/executor.py), so what's shown is what runs.
 * No imports: tested with `npm test`.
 */
const orderOf = (e: any): number => (typeof e.data?.order === 'number' ? e.data.order : 0)

/** A node's incoming connections, in input order. */
export function inputEdges(edges: any[] | undefined, target: string): any[] {
  return (edges ?? []).filter((e) => e.target === target)
    .sort((a, b) => orderOf(a) - orderOf(b) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0))
}

/** The variable the i-th input arrives as. */
export const inputName = (i: number) => (i === 0 ? 'df' : `df${i + 1}`)

/** data for a new connection to `target`: it becomes the last input. */
export const lastInput = (edges: any[], target: string) =>
  ({ order: 1 + Math.max(0, ...edges.filter((e) => e.target === target).map(orderOf)) })

/** The connections with the current input order of `target` written down, for
 *  when one is about to be replaced by another with a new id. */
export function fixOrder(edges: any[], target: string): any[] {
  const at = new Map(inputEdges(edges, target).map((e, i) => [e.id, i + 1]))
  return at.size < 2 ? edges : edges.map((e) => (at.has(e.id) ? { ...e, data: { ...e.data, order: at.get(e.id) } } : e))
}
