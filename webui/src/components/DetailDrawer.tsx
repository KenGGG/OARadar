import { type ReactNode, useLayoutEffect, useRef } from "react"

/** A single native modal owns focus, keyboard dismissal and background isolation. */
export function DetailDrawer({ title, close, wide, children }: {
  title: string
  close: () => void
  wide?: boolean
  children: ReactNode
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useLayoutEffect(() => {
    const dialog = ref.current
    if (!dialog) return
    const trigger = document.activeElement
    const overflow = document.body.style.overflow
    document.body.style.overflow = "hidden"
    dialog.showModal()
    return () => {
      dialog.close()
      document.body.style.overflow = overflow
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus({ preventScroll: true })
    }
  }, [])
  return <dialog className="drawer-layer" ref={ref} aria-label={title}
    onCancel={event => { event.preventDefault(); close() }}>
    <button type="button" className="drawer-scrim" aria-label="关闭详情" tabIndex={-1} onClick={close}/>
    <div className={wide ? "drawer workflow-drawer" : "drawer"}>{children}</div>
  </dialog>
}
