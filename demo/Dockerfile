# Build from the repository root with demo/Dockerfile.dockerignore.
FROM node:24-alpine AS browser
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/vite.demo.config.ts ./
COPY frontend/public/atlas-logo.png ./public/
COPY frontend/src/index.css ./src/
COPY frontend/src/components/Sidebar.tsx frontend/src/components/Login.css frontend/src/components/MobileNavigationPreview.css ./src/components/
COPY frontend/src/playground/ ./src/playground/
RUN npm run build:demo

FROM node:24-alpine AS service
WORKDIR /app/demo
COPY demo/package.json demo/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts
COPY demo/app.mjs demo/store.mjs demo/config.mjs demo/server.mjs demo/sheet-reader.mjs demo/schema.sql ./
COPY demo/public ./public/
COPY --from=browser /app/demo/dist ./dist/
USER node
CMD ["node", "server.mjs"]
