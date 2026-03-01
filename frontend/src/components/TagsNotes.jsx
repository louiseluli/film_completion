import React, { useState, useEffect, useCallback, useRef } from "react";
import { getTitleTags, addTitleTag, removeTitleTag, getTitleNote, saveTitleNote } from "../api";

/**
 * TagsNotes — Self-contained component for managing tags and notes on a title.
 *
 * Tags: Gold chips with X remove button + text input to add.
 * Notes: Textarea with debounced auto-save (500ms).
 */
export default function TagsNotes({ tconst }) {
  const [tags, setTags] = useState([]);
  const [tagInput, setTagInput] = useState("");
  const [note, setNote] = useState("");
  const [noteStatus, setNoteStatus] = useState(""); // "saving" | "saved" | ""
  const debounceRef = useRef(null);

  // Load tags and note on mount / tconst change
  useEffect(() => {
    getTitleTags(tconst)
      .then(data => setTags(data || []))
      .catch(() => setTags([]));
    getTitleNote(tconst)
      .then(data => setNote(data?.note || ""))
      .catch(() => setNote(""));
  }, [tconst]);

  // Add tag
  const handleAddTag = useCallback(async () => {
    const tag = tagInput.trim().toLowerCase();
    if (!tag) return;
    try {
      await addTitleTag(tconst, tag);
      setTags(prev => [...prev, { tag, createdAt: new Date().toISOString() }]);
      setTagInput("");
    } catch {
      // Tag may already exist
    }
  }, [tconst, tagInput]);

  // Remove tag
  const handleRemoveTag = useCallback(async (tag) => {
    try {
      await removeTitleTag(tconst, tag);
      setTags(prev => prev.filter(t => t.tag !== tag));
    } catch {
      // Ignore
    }
  }, [tconst]);

  // Debounced note save
  const handleNoteChange = useCallback((value) => {
    setNote(value);
    setNoteStatus("saving");
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(async () => {
      try {
        await saveTitleNote(tconst, value);
        setNoteStatus("saved");
        setTimeout(() => setNoteStatus(""), 2000);
      } catch {
        setNoteStatus("");
      }
    }, 500);
  }, [tconst]);

  return (
    <div className="space-y-4">
      {/* Tags */}
      <div>
        <h3 className="text-sm font-medium text-fc-text-sec mb-2">Tags</h3>
        <div className="flex flex-wrap gap-1.5 mb-2">
          {tags.map(t => (
            <span
              key={t.tag}
              className="inline-flex items-center gap-1 bg-fc-gold/15 text-fc-gold px-2.5 py-1 rounded-full text-xs font-medium"
            >
              {t.tag}
              <button
                onClick={() => handleRemoveTag(t.tag)}
                className="text-fc-gold/60 hover:text-fc-gold transition-colors ml-0.5"
                title="Remove tag"
              >
                ×
              </button>
            </span>
          ))}
        </div>
        <div className="flex gap-2">
          <input
            type="text"
            value={tagInput}
            onChange={e => setTagInput(e.target.value)}
            onKeyDown={e => e.key === "Enter" && handleAddTag()}
            placeholder="Add a tag…"
            maxLength={50}
            className="flex-1 bg-fc-bg-sec text-fc-text text-sm border border-fc-border rounded-lg px-3 py-1.5 focus:outline-none focus:border-fc-gold/50 placeholder:text-fc-text-sec/50"
          />
          <button
            onClick={handleAddTag}
            disabled={!tagInput.trim()}
            className="bg-fc-gold/20 text-fc-gold px-3 py-1.5 rounded-lg text-sm font-medium hover:bg-fc-gold/30 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
          >
            Add
          </button>
        </div>
      </div>

      {/* Notes */}
      <div>
        <div className="flex items-center justify-between mb-2">
          <h3 className="text-sm font-medium text-fc-text-sec">Notes</h3>
          {noteStatus && (
            <span className="text-xs text-fc-text-sec animate-pulse">
              {noteStatus === "saving" ? "Saving…" : "✓ Saved"}
            </span>
          )}
        </div>
        <textarea
          value={note}
          onChange={e => handleNoteChange(e.target.value)}
          placeholder="Add personal notes about this film…"
          rows={3}
          className="w-full bg-fc-bg-sec text-fc-text text-sm border border-fc-border rounded-lg px-3 py-2 focus:outline-none focus:border-fc-gold/50 placeholder:text-fc-text-sec/50 resize-y"
        />
      </div>
    </div>
  );
}
