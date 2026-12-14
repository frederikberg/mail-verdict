import * as React from "react"

const MOBILE_BREAKPOINT = 768
const DOCK_BREAKPOINT = 1024

export function useIsMobile() {
  const [isMobile, setIsMobile] = React.useState<boolean | undefined>(undefined)

  React.useEffect(() => {
    const mql = window.matchMedia(`(max-width: ${MOBILE_BREAKPOINT - 1}px)`)
    const onChange = () => {
      setIsMobile(window.innerWidth < MOBILE_BREAKPOINT)
    }
    mql.addEventListener("change", onChange)
    setIsMobile(window.innerWidth < MOBILE_BREAKPOINT)
    return () => mql.removeEventListener("change", onChange)
  }, [])

  return !!isMobile
}

/** True from the first client render on a screen wide enough for the
 * docked assistant -- unlike `useIsMobile`, which answers desktop until
 * its effect has run, so a phone never mounts what only wide screens have. */
export function useIsWideScreen(): boolean {
  return React.useSyncExternalStore(
    (onChange) => {
      const mql = window.matchMedia(`(min-width: ${DOCK_BREAKPOINT}px)`)
      mql.addEventListener("change", onChange)
      return () => mql.removeEventListener("change", onChange)
    },
    () => window.innerWidth >= DOCK_BREAKPOINT,
    () => false,
  )
}
