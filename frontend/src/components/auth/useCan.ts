import { useAuth } from './AuthGate'

/** Whether the person signed in may do this (a name from the backend's
 *  permission catalogue), in at least one project or, with `everywhere`, in
 *  all of them. Only for what to show: the server decides. */
export function useCan() {
  const { status } = useAuth()
  return (permission: string, everywhere = false) =>
    !!status && ((everywhere ? status.permissions_everywhere : undefined) ?? status.permissions).includes(permission)
}
