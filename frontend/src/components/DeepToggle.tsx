import { useAppDispatch, useAppSelector } from '../app/hooks'
import { toggleDeep } from '../features/streamSlice'

type Props = {
  onRequireAuth?: () => void
}

export default function DeepToggle({ onRequireAuth }: Props) {
  const dispatch = useAppDispatch()
  const deep = useAppSelector((state) => state.stream.deep)
  const token = useAppSelector((state) => state.auth.token)

  function onClick() {
    if (!token && onRequireAuth) {
      onRequireAuth()
      return
    }
    dispatch(toggleDeep())
  }

  return (
    <button
      type="button"
      className={`deep-toggle${deep ? ' active' : ''}`}
      aria-pressed={deep}
      onClick={onClick}
    >
      DEEP
    </button>
  )
}
