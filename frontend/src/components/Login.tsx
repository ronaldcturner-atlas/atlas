import React, { useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { useAuth } from '../contexts/AuthContext'
import { DEFAULT_AUTHENTICATED_PATH } from '../utils/regressionRules'
import './Login.css'

export default function Login() {
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [isLoading, setIsLoading] = useState(false)
  const { login } = useAuth()
  const navigate = useNavigate()
  const location = useLocation()

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (isLoading) return
    setError('')
    setIsLoading(true)

    try {
      await login(email.trim().toLowerCase(), password)
      const requestedPath = `${location.pathname}${location.search}${location.hash}`
      const galleryAnchor = location.pathname === '/' && !location.search && ['#desktop', '#mobile'].includes(location.hash)
      const destination = requestedPath === '/' || galleryAnchor ? DEFAULT_AUTHENTICATED_PATH : requestedPath
      navigate(destination, { replace: true })
    } catch (err) {
      setError(err instanceof Error && !(err instanceof TypeError) ? err.message : 'Unable to reach ATLAS. Please try again.')
    } finally {
      setIsLoading(false)
    }
  }

  return (
    <form className="member-login" aria-label="Registered user login" method="post" onSubmit={handleSubmit}>
      <label htmlFor="email">
        Email
        <input id="email" name="email" type="email" required autoComplete="username"
          value={email} onChange={e => setEmail(e.target.value)} disabled={isLoading} />
      </label>
      <label htmlFor="password">
        Password
        <input id="password" name="password" type="password" required autoComplete="current-password"
          value={password} onChange={e => setPassword(e.target.value)} disabled={isLoading} />
      </label>
      <button type="submit" disabled={isLoading}>{isLoading ? 'Logging in…' : 'Log in'}</button>
      {error && <div role="alert">{error}</div>}
    </form>
  )
}
