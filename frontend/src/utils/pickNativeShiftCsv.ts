import * as DocumentPicker from "expo-document-picker";
import { File } from "expo-file-system";

const MAX_CSV_SIZE = 1024 * 1024;
const FILE_TOO_LARGE = "Il CSV supera 1 MB. Carica un file per un solo mese.";

export async function pickNativeShiftCsv(): Promise<{ name: string; text: string } | null> {
  // Android document providers don't all report the same MIME type for .csv.
  const result = await DocumentPicker.getDocumentAsync({
    type: "*/*",
    multiple: false,
    copyToCacheDirectory: true,
  });
  if (result.canceled) return null;

  const asset = result.assets[0];
  if (!asset) return null;
  const temporary = new File(asset.uri);
  try {
    if (!/\.csv$/i.test(asset.name)) throw new Error("Seleziona un file con estensione .csv.");
    if (Math.max(asset.size ?? 0, temporary.size) > MAX_CSV_SIZE) throw new Error(FILE_TOO_LARGE);
    const text = await temporary.text();
    if (text.length > MAX_CSV_SIZE) throw new Error(FILE_TOO_LARGE);
    if (!text.trim()) throw new Error("Il file CSV è vuoto.");
    return { name: asset.name, text };
  } finally {
    // The picker created this copy in the app cache, not in the original folder.
    try { temporary.delete(); } catch { /* Cache can be reclaimed by Android. */ }
  }
}
