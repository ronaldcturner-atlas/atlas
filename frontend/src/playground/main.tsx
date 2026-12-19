import React from 'react'
import { createRoot } from 'react-dom/client'
import '../index.css'
import '../components/Login.css'
import '../components/MobileNavigationPreview.css'
import Playground from './Playground'

createRoot(document.getElementById('root')!).render(
  <React.StrictMode><Playground /></React.StrictMode>
)
