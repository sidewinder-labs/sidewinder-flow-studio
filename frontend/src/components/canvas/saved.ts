// Between saved nodes and React Flow's (Canvas.tsx, src/live).
import type { Node } from '@xyflow/react'

/** A saved node as React Flow 12 should see it. Files written by older
 *  versions can hold React Flow 11's measured size as width/height (and
 *  positionAbsolute); in 12, width/height fix a node's size, so a processor
 *  would stop growing with its content. Only annotations have a size: the one
 *  their user gave them, stored in `style`. */
export function fromSaved(n: any): Node {
  const { width, height, positionAbsolute: _pa, measured: _m, ...rest } = n
  if (n.type !== 'annotation') return rest
  const w = n.style?.width ?? width, h = n.style?.height ?? height
  return { ...rest, ...(w != null ? { width: w } : {}), ...(h != null ? { height: h } : {}) }
}

/** What is saved: React Flow's runtime fields (measured size, drag and
 *  resize state) stay out of the flow file. The backend drops width/height as
 *  canvas state, so an annotation's size — which React Flow 12's resizer sets
 *  as width/height — is saved in `style`, as React Flow 11 kept it. */
export function toSaved(n: Node): Node {
  const { measured: _m, dragging: _d, resizing: _r, ...rest } = n as any
  if (n.type !== 'annotation' || (n.width == null && n.height == null)) return rest
  return { ...rest, style: { ...n.style,
    ...(n.width != null ? { width: n.width } : {}), ...(n.height != null ? { height: n.height } : {}) } }
}
export const savedNodes = (ns: Node[]) => ns.map(toSaved)
