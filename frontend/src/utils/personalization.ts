import { useCallback, useState } from "react";
import { useFocusEffect } from "expo-router";
import { Platform } from "react-native";
import { storage } from "@/src/utils/storage";
import { avatarUri } from "./avatarFile";

export const supportsPersonalization = Platform.OS === "web";
export const THEMES = {
  classic: { label: "Originale", colors: ["#DCEBFF", "#F5F8FC", "#FFF3C9"] },
  sea: { label: "Mare", colors: ["#C1E8FA", "#EFFBFF", "#C7E9ED"] },
  sunset: { label: "Tramonto", colors: ["#FFD7CF", "#FFF4EB", "#FFE6BB"] },
  olive: { label: "Olivo", colors: ["#D7EACB", "#F1F7E7", "#F5EAB7"] },
  lavender: { label: "Lavanda", colors: ["#DED5FA", "#FAF4FF", "#D1DEF8"] },
} as const;
export type ThemeId = keyof typeof THEMES;
type Preferences = { theme: ThemeId; avatar: string | null };
export const DEFAULT_PREFERENCES: Preferences = { theme: "classic", avatar: null };
const key = (id: string) => `personalization_v1_${id}`;

export function parsePreferences(raw: string): Preferences {
  try {
    const data = JSON.parse(raw);
    return {
      theme: typeof data.theme === "string" && Object.prototype.hasOwnProperty.call(THEMES, data.theme) ? data.theme : "classic",
      avatar: typeof data.avatar === "string" ? data.avatar : null,
    };
  } catch { return DEFAULT_PREFERENCES; }
}

export function usePersonalization(id?: string) {
  const [stored, setStored] = useState<{ id: string; settings: Preferences }>();
  const settings = stored && stored.id === id ? stored.settings : DEFAULT_PREFERENCES;
  const ready = !!stored && stored.id === id;
  useFocusEffect(useCallback(() => {
    if (!id || !supportsPersonalization) return;
    let active = true;
    void storage.getItem<string>(key(id), "").then((raw) => {
      if (active) setStored({ id, settings: parsePreferences(raw ?? "") });
    });
    return () => { active = false; };
  }, [id]));
  const save = async (next: Preferences) => {
    if (!id || !supportsPersonalization || !ready || !await storage.setItem(key(id), JSON.stringify(next))) {
      throw new Error("Non è stato possibile salvare la personalizzazione.");
    }
    setStored({ id, settings: next });
  };
  return { settings, ready, save, photo: avatarUri(settings.avatar) };
}
