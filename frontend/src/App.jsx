import React from "react";
import {
  BrowserRouter as Router,
  Routes,
  Route,
  Link,
  NavLink,
} from "react-router-dom";
import HomePage from "./components/HomePage";
import PersonPage from "./components/PersonPage";
import IntersectionView from "./components/IntersectionView";
import TitleDetail from "./components/TitleDetail";
import AddWatched from "./components/AddWatched";
import BrowsePage from "./components/BrowsePage";
import DiscoverPage from "./components/DiscoverPage";
import MovieSearcher from "./components/MovieSearcher";
import LabFeatures from "./components/LabFeatures";

export default function App() {
  return (
    <Router>
      <div className="min-h-screen bg-fc-bg text-fc-text font-body">
        {/* ─── Top Navigation ─── */}
        <nav className="sticky top-0 z-50 bg-fc-bg/80 backdrop-blur border-b border-fc-border">
          <div className="max-w-7xl mx-auto flex items-center justify-between px-6 h-14">
            <Link
              to="/"
              className="font-display text-xl text-fc-gold hover:text-fc-amber transition-colors"
            >
              Film Completion
            </Link>
            <div className="flex items-center gap-6 text-sm">
              <NavLink
                to="/"
                end
                className={({ isActive }) =>
                  `transition-colors ${isActive ? "text-fc-gold font-medium" : "text-fc-text-sec hover:text-fc-text"}`
                }
              >
                Home
              </NavLink>
              <NavLink
                to="/intersection"
                className={({ isActive }) =>
                  `transition-colors ${isActive ? "text-fc-gold font-medium" : "text-fc-text-sec hover:text-fc-text"}`
                }
              >
                Compare
              </NavLink>
              <NavLink
                to="/add-watched"
                className={({ isActive }) =>
                  `transition-colors ${isActive ? "text-fc-gold font-medium" : "text-fc-text-sec hover:text-fc-text"}`
                }
              >
                Add Films
              </NavLink>
              <NavLink
                to="/recommendations"
                className={({ isActive }) =>
                  `transition-colors ${isActive ? "text-fc-gold font-medium" : "text-fc-text-sec hover:text-fc-text"}`
                }
              >
                Discover
              </NavLink>
              <NavLink
                to="/search"
                className={({ isActive }) =>
                  `transition-colors ${isActive ? "text-fc-gold font-medium" : "text-fc-text-sec hover:text-fc-text"}`
                }
              >
                Movie Searcher
              </NavLink>
              <span className="w-px h-4 bg-fc-border" aria-hidden="true" />
              <NavLink
                to="/lab/features"
                title="Advanced / Lab — diagnostic tools, not part of normal use"
                className={({ isActive }) =>
                  `transition-colors text-xs uppercase tracking-wide ${isActive ? "text-fc-gold font-medium" : "text-fc-text-sec/50 hover:text-fc-text-sec"}`
                }
              >
                Lab
              </NavLink>
            </div>
          </div>
        </nav>

        {/* ─── Routes ─── */}
        <main className="max-w-7xl mx-auto px-6 py-8">
          <Routes>
            <Route path="/" element={<HomePage />} />
            <Route path="/person/:nconst" element={<PersonPage />} />
            <Route path="/intersection" element={<IntersectionView />} />
            <Route path="/title/:tconst" element={<TitleDetail />} />
            <Route path="/add-watched" element={<AddWatched />} />
            <Route path="/browse" element={<BrowsePage />} />
            <Route path="/recommendations" element={<DiscoverPage />} />
            <Route path="/search" element={<MovieSearcher />} />
            <Route path="/lab/features" element={<LabFeatures />} />
            <Route
              path="*"
              element={
                <div className="text-center py-20 animate-fade-in-up">
                  <h1 className="font-display text-5xl text-fc-text">404</h1>
                  <p className="text-fc-text-sec mt-3">Page not found.</p>
                  <Link
                    to="/"
                    className="text-fc-gold hover:text-fc-amber text-sm mt-4 inline-block transition-colors"
                  >
                    ← Back to home
                  </Link>
                </div>
              }
            />
          </Routes>
        </main>

        {/* ─── Footer ─── */}
        <footer className="border-t border-fc-border py-6 text-center text-xs text-fc-text-sec/60">
          Built with IMDb non-commercial datasets. For personal use only.
        </footer>
      </div>
    </Router>
  );
}
