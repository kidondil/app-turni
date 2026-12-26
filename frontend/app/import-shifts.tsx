import React, { useMemo, useState } from "react";
import {
  ActivityIndicator,
  Alert,
  Platform,
  ScrollView,
  StyleSheet,
  Switch,
  Text,
  TouchableOpacity,
  View,
} from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { useRouter } from "expo-router";
import { Ionicons } from "@expo/vector-icons";
import { apiErrorMessage, apiRequest } from "@/src/api";
import { useUser, User } from "@/src/context/UserContext";
import { colors, monthNamesIt, SHIFT_TYPES, shiftStyle } from "@/src/theme";
import { formatIsoDateIt } from "@/src/utils/dates";
import {
  ImportRole,
  normalizeImportName,
  parseShiftImportCsv,
  ShiftImportAbsenceRow,
  ShiftImportRow,
} from "@/src/utils/shiftImport";
import { canCoverRole } from "@/src/utils/roles";
import { pickNativeShiftCsv } from "@/src/utils/pickNativeShiftCsv";

type ImportTeam = {
  date: string;
  shift_type: string;
  user_ids: string[];
};

type ImportResult = {
  month: string;
  teams: number;
  assignments: number;
  absences: number;
  replaced: boolean;
};

type ImportAbsence = {
  user_id: string;
  start_date: string;
  end_date: string;
  absence_type: ShiftImportAbsenceRow["absence_type"];
};

const TEMPLATE = [
  "Data;Data fine;Turno;Autista;Capoturno;Soccorritore;Assente;Tipo assenza",
  "01/09/2026;;Mattina;Cognome Nome;Cognome Nome;Cognome Nome;;",
  "01/09/2026;;Pomeriggio;Cognome Nome;Cognome Nome;Cognome Nome;;",
  "01/09/2026;;Trasporti;Cognome Nome;Cognome Nome;Cognome Nome;;",
  "01/09/2026;;Notte;Cognome Nome;Cognome Nome;Cognome Nome;;",
  "01/09/2026;30/09/2026;;;;;Cagnin Giorgia;Malattia",
  "03/09/2026;06/09/2026;;;;;Cognome Nome;Ferie",
].join("\r\n");

const roleFields: { field: "autista" | "capoturno" | "soccorritore"; role: ImportRole }[] = [
  { field: "autista", role: "Autista" },
  { field: "capoturno", role: "Capoturno" },
  { field: "soccorritore", role: "Soccorritore" },
];

export default function ImportShiftsScreen() {
  const { currentUser, users } = useUser();
  const router = useRouter();
  const [fileName, setFileName] = useState("");
  const [csvText, setCsvText] = useState("");
  const [replaceMonth, setReplaceMonth] = useState(false);
  const [replaceVacations, setReplaceVacations] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [picking, setPicking] = useState(false);

  const parsed = useMemo(() => parseShiftImportCsv(csvText), [csvText]);
  const validation = useMemo(() => {
    const errors = [...parsed.errors];
    const lookup = new Map(users.map((user) => [normalizeImportName(user.name), user]));
    const teams: ImportTeam[] = [];
    const absences: ImportAbsence[] = [];
    const secondary = new Set<string>();
    parsed.rows.forEach((row) => {
      const selected: User[] = [];
      roleFields.forEach(({ field, role }) => {
        const name = row[field];
        const user = lookup.get(normalizeImportName(name));
        if (!user) {
          errors.push(`Riga ${row.line}: “${name}” non è presente nell'app`);
        } else if (!canCoverRole(user, role)) {
          errors.push(`Riga ${row.line}: ${name} non è abilitato come ${role}`);
        } else {
          selected.push(user);
          if (user.role !== role) secondary.add(`${user.name}: da ${user.role} a ${role}`);
        }
      });
      if (selected.length === 3) {
        teams.push({
          date: row.date,
          shift_type: row.shift_type,
          user_ids: selected.map((user) => user.id),
        });
      }
    });

    parsed.absences.forEach((absence) => {
      const user = lookup.get(normalizeImportName(absence.person));
      if (!user) {
        errors.push(`Riga ${absence.line}: “${absence.person}” non è presente nell'app`);
      } else if (user.role === "Volontario") {
        errors.push(`Riga ${absence.line}: non puoi importare assenze per un volontario`);
      } else {
        absences.push({
          user_id: user.id,
          start_date: absence.start_date,
          end_date: absence.end_date,
          absence_type: absence.absence_type,
        });
      }
    });

    const months = new Set([
      ...parsed.rows.map((row) => row.date.slice(0, 7)),
      ...parsed.absences.flatMap((absence) => [absence.start_date.slice(0, 7), absence.end_date.slice(0, 7)]),
    ]);
    if (months.size > 1) errors.push("Il file deve contenere un solo mese");
    return { errors: [...new Set(errors)], teams, absences, secondary: [...secondary] };
  }, [parsed, users]);

  const rowsByDate = useMemo(() => {
    const grouped = new Map<string, ShiftImportRow[]>();
    parsed.rows.forEach((row) => {
      const rows = grouped.get(row.date) || [];
      rows.push(row);
      grouped.set(row.date, rows);
    });
    return [...grouped.entries()].sort(([left], [right]) => left.localeCompare(right));
  }, [parsed.rows]);

  const countByType = useMemo(() => Object.fromEntries(
    SHIFT_TYPES.map((type) => [type, parsed.rows.filter((row) => row.shift_type === type).length]),
  ), [parsed.rows]);

  const monthLabel = useMemo(() => {
    const monthString = parsed.rows[0]?.date.slice(0, 7) || parsed.absences[0]?.start_date.slice(0, 7);
    if (!monthString) return "";
    const [year, month] = monthString.split("-").map(Number);
    return `${monthNamesIt[month - 1]} ${year}`;
  }, [parsed.rows, parsed.absences]);

  if (!currentUser?.is_admin) {
    return (
      <SafeAreaView style={styles.centered}>
        <Text style={styles.title}>Accesso riservato all’amministratore</Text>
      </SafeAreaView>
    );
  }

  const loadFile = (name: string, text: string) => {
    setFileName(name);
    setReplaceMonth(false);
    setReplaceVacations(false);
    setCsvText(text);
  };

  const chooseFile = async () => {
    if (picking || submitting) return;
    if (Platform.OS === "android") {
      setPicking(true);
      try {
        const file = await pickNativeShiftCsv();
        if (file) loadFile(file.name, file.text);
      } catch (error) {
        Alert.alert("Impossibile aprire il CSV", apiErrorMessage(error));
      } finally {
        setPicking(false);
      }
      return;
    }
    if (Platform.OS !== "web" || typeof document === "undefined") {
      Alert.alert("Disponibile sul sito", "Per importare il CSV apri l’app dal browser.");
      return;
    }
    const input = document.createElement("input");
    input.type = "file";
    input.accept = ".csv,text/csv";
    input.onchange = async () => {
      const file = input.files?.[0];
      if (!file) return;
      try {
        loadFile(file.name, await file.text());
      } catch (error) {
        Alert.alert("Impossibile aprire il CSV", apiErrorMessage(error));
      }
    };
    input.click();
  };

  const downloadTemplate = () => {
    if (Platform.OS !== "web" || typeof document === "undefined") return;
    const blob = new Blob([TEMPLATE], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "modello-importazione-turni.csv";
    anchor.click();
    URL.revokeObjectURL(url);
  };

  const submit = async (confirmed: boolean) => {
    setSubmitting(true);
    try {
      const result = await apiRequest<ImportResult>("/api/shifts/import", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          teams: validation.teams,
          absences: validation.absences,
          replace_month: replaceMonth,
          replace_imported_vacations: replaceMonth && replaceVacations,
          confirm_secondary_roles: confirmed,
        }),
      });
      Alert.alert(
        "Importazione completata",
        `${result.teams} squadre, ${result.assignments} assegnazioni e ${result.absences} assenze importate.`,
        [{ text: "Apri calendario", onPress: () => router.replace("/(tabs)/calendar") }],
      );
    } catch (error) {
      Alert.alert("Importazione non riuscita", apiErrorMessage(error));
    } finally {
      setSubmitting(false);
    }
  };

  const confirmImport = () => {
    if (picking || submitting || validation.errors.length > 0 || (validation.teams.length === 0 && validation.absences.length === 0)) return;
    const roleWarning = validation.secondary.length
      ? `\n\nRuoli diversi da quelli principali:\n${validation.secondary.join("\n")}\n\nConfermi anche queste assegnazioni?` : "";
    Alert.alert(
      replaceMonth ? `Sostituire ${monthLabel}?` : `Aggiornare ${monthLabel}?`,
      (replaceMonth
        ? `I turni e le malattie importate per il mese verranno sostituiti dal file.${replaceVacations ? " Anche tutte le ferie importate per il mese saranno sostituite." : " Le ferie già importate saranno conservate."} Le assenze registrate nell’app non verranno cancellate.`
        : "Saranno aggiornati soltanto i turni e le assenze presenti nel file; gli altri resteranno invariati.") + roleWarning,
      [
        { text: "Annulla", style: "cancel" },
        { text: replaceMonth ? "Sostituisci mese" : "Importa", style: replaceMonth ? "destructive" : "default", onPress: () => void submit(!!roleWarning) },
      ],
    );
  };

  return (
    <SafeAreaView style={styles.container} edges={["top"]}>
      <View style={styles.header}>
        <TouchableOpacity onPress={() => router.back()} style={styles.headerButton}>
          <Ionicons name="chevron-back" size={26} color={colors.textPrimary} />
        </TouchableOpacity>
        <Text style={styles.headerTitle}>Importa turni</Text>
        <View style={styles.headerButton} />
      </View>

      <ScrollView contentContainerStyle={styles.content}>
        <View style={styles.infoCard}>
          <Ionicons name="document-text-outline" size={24} color={colors.textPrimary} />
          <View style={{ flex: 1 }}>
            <Text style={styles.infoTitle}>Un file, tutto il mese</Text>
            <Text style={styles.infoText}>Carica un CSV con squadre e righe di Ferie o Malattia. Puoi anche caricare solo le assenze, senza sostituire i turni.</Text>
          </View>
        </View>

        <TouchableOpacity style={styles.primaryButton} onPress={chooseFile} disabled={picking || submitting} testID="choose-import-file">
          <Ionicons name="cloud-upload-outline" size={21} color={colors.primaryFg} />
          <Text style={styles.primaryButtonText}>{picking ? "Apertura file…" : fileName ? "Scegli un altro file" : "Scegli file CSV"}</Text>
        </TouchableOpacity>
        {Platform.OS === "web" && <TouchableOpacity style={styles.secondaryButton} onPress={downloadTemplate}>
          <Ionicons name="download-outline" size={19} color={colors.textPrimary} />
          <Text style={styles.secondaryButtonText}>Scarica modello CSV</Text>
        </TouchableOpacity>}
        {fileName && <Text style={styles.fileName}>File: {fileName}</Text>}

        {csvText.length > 0 && (
          <>
            <Text style={styles.sectionTitle}>Controllo del file</Text>
            {validation.errors.length > 0 ? (
              <View style={styles.errorCard}>
                <View style={styles.cardHeader}>
                  <Ionicons name="alert-circle" size={20} color="#991B1B" />
                  <Text style={styles.errorTitle}>{validation.errors.length} problemi da correggere</Text>
                </View>
                {validation.errors.slice(0, 20).map((error) => (
                  <Text key={error} style={styles.errorText}>• {error}</Text>
                ))}
                {validation.errors.length > 20 && (
                  <Text style={styles.errorText}>…e altri {validation.errors.length - 20} problemi</Text>
                )}
              </View>
            ) : (
              <View style={styles.successCard}>
                <Ionicons name="checkmark-circle" size={22} color="#047857" />
                <View style={{ flex: 1 }}>
                  <Text style={styles.successTitle}>File valido: {monthLabel}</Text>
                  <Text style={styles.successText}>{parsed.rows.length} squadre · {parsed.rows.length * 3} assegnazioni · {parsed.absences.length} assenze</Text>
                </View>
              </View>
            )}

            <View style={styles.counters}>
              {SHIFT_TYPES.map((type) => {
                const palette = shiftStyle(type);
                return (
                  <View key={type} style={[styles.counter, { backgroundColor: palette.bg, borderColor: palette.border }]}>
                    <Text style={[styles.counterNumber, { color: palette.text }]}>{countByType[type] || 0}</Text>
                    <Text style={[styles.counterLabel, { color: palette.text }]}>{type}</Text>
                  </View>
                );
              })}
            </View>

            <View style={styles.modeCard}>
              <View style={{ flex: 1 }}>
                <Text style={styles.modeTitle}>Sostituisci tutto il mese</Text>
                <Text style={styles.modeText}>
                  {replaceMonth
                    ? "Turni e malattie importate del mese saranno sostituiti dal file."
                    : "Aggiorna solo squadre e assenze presenti nel file."}
                </Text>
              </View>
              <Switch
                value={replaceMonth}
                disabled={parsed.rows.length === 0}
                onValueChange={(value) => {
                  setReplaceMonth(value);
                  if (!value) setReplaceVacations(false);
                }}
                trackColor={{ false: colors.borderStrong, true: colors.primaryDark }}
                thumbColor={colors.surface}
              />
            </View>

            <Text style={styles.sectionTitle}>Anteprima</Text>
            {rowsByDate.map(([date, rows]) => (
              <View key={date} style={styles.dayCard}>
                <Text style={styles.dayTitle}>{formatIsoDateIt(date)}</Text>
                {rows.map((row) => {
                  const palette = shiftStyle(row.shift_type);
                  return (
                    <View key={`${row.date}-${row.shift_type}`} style={styles.previewRow}>
                      <View style={[styles.shiftBadge, { backgroundColor: palette.bg, borderColor: palette.border }]}>
                        <Text style={[styles.shiftBadgeText, { color: palette.text }]}>{row.shift_type}</Text>
                      </View>
                      <Text style={styles.previewNames} numberOfLines={2}>
                        {row.autista} · {row.capoturno} · {row.soccorritore}
                      </Text>
                    </View>
                  );
                })}
              </View>
            ))}

            {replaceMonth && (
              <TouchableOpacity
                accessibilityRole="checkbox"
                accessibilityState={{ checked: replaceVacations }}
                onPress={() => setReplaceVacations((value) => !value)}
                style={styles.infoCard}
              >
                <Ionicons name={replaceVacations ? "checkbox-outline" : "square-outline"} size={24} color={colors.textPrimary} />
                <View style={{ flex: 1 }}>
                  <Text style={styles.infoTitle}>Sostituisci anche le ferie già importate</Text>
                  <Text style={styles.infoText}>Attivalo solo se il CSV contiene tutte le ferie corrette del mese. Le richieste dell’app restano intatte.</Text>
                </View>
              </TouchableOpacity>
            )}

            {parsed.absences.length > 0 && (
              <View style={styles.dayCard}>
                <Text style={styles.dayTitle}>Assenze da importare</Text>
                {parsed.absences.map((absence: ShiftImportAbsenceRow) => (
                  <View key={`${absence.person}-${absence.start_date}-${absence.end_date}`} style={styles.previewRow}>
                    <View style={[styles.shiftBadge, { backgroundColor: "#EDE9FE", borderColor: "#A78BFA" }]}>
                      <Text style={[styles.shiftBadgeText, { color: "#5B21B6" }]}>{absence.absence_type}</Text>
                    </View>
                    <Text style={styles.previewNames}>
                      {absence.person} · {formatIsoDateIt(absence.start_date)}–{formatIsoDateIt(absence.end_date)}
                    </Text>
                  </View>
                ))}
              </View>
            )}

            <TouchableOpacity
              style={[styles.importButton, (validation.errors.length > 0 || submitting) && styles.disabled]}
              disabled={validation.errors.length > 0 || submitting || picking}
              onPress={confirmImport}
              testID="confirm-import"
            >
              {submitting ? (
                <ActivityIndicator color={colors.primaryFg} />
              ) : (
                <>
                  <Ionicons name="checkmark-circle-outline" size={22} color={colors.primaryFg} />
                  <Text style={styles.importButtonText}>Conferma importazione</Text>
                </>
              )}
            </TouchableOpacity>
          </>
        )}
      </ScrollView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1, backgroundColor: colors.background },
  centered: { flex: 1, alignItems: "center", justifyContent: "center", backgroundColor: colors.background },
  title: { fontSize: 18, fontWeight: "700", color: colors.textPrimary },
  header: { flexDirection: "row", alignItems: "center", paddingHorizontal: 12, paddingVertical: 10 },
  headerButton: { width: 42, height: 42, alignItems: "center", justifyContent: "center" },
  headerTitle: { flex: 1, textAlign: "center", fontSize: 20, fontWeight: "700", color: colors.textPrimary },
  content: { width: "100%", maxWidth: 900, alignSelf: "center", paddingHorizontal: 16, paddingBottom: 50 },
  infoCard: { flexDirection: "row", gap: 12, padding: 16, borderRadius: 16, backgroundColor: colors.surface, borderWidth: 1, borderColor: colors.border, marginBottom: 14 },
  infoTitle: { fontSize: 15, fontWeight: "700", color: colors.textPrimary, marginBottom: 3 },
  infoText: { fontSize: 13, color: colors.textSecondary, lineHeight: 18 },
  primaryButton: { flexDirection: "row", alignItems: "center", justifyContent: "center", gap: 8, backgroundColor: colors.primary, borderRadius: 13, paddingVertical: 14 },
  primaryButtonText: { color: colors.primaryFg, fontWeight: "700", fontSize: 15 },
  secondaryButton: { flexDirection: "row", alignItems: "center", justifyContent: "center", gap: 8, borderWidth: 1, borderColor: colors.border, backgroundColor: colors.surface, borderRadius: 13, paddingVertical: 12, marginTop: 8 },
  secondaryButtonText: { color: colors.textPrimary, fontWeight: "600", fontSize: 14 },
  fileName: { color: colors.textSecondary, fontSize: 12, marginTop: 8, textAlign: "center" },
  sectionTitle: { fontSize: 17, fontWeight: "700", color: colors.textPrimary, marginTop: 24, marginBottom: 10 },
  errorCard: { padding: 14, borderRadius: 14, backgroundColor: "#FEE2E2", borderWidth: 1, borderColor: "#FCA5A5", gap: 4 },
  cardHeader: { flexDirection: "row", alignItems: "center", gap: 7, marginBottom: 5 },
  errorTitle: { color: "#991B1B", fontWeight: "700", fontSize: 14 },
  errorText: { color: "#991B1B", fontSize: 12, lineHeight: 17 },
  successCard: { flexDirection: "row", alignItems: "center", gap: 10, padding: 14, borderRadius: 14, backgroundColor: "#D1FAE5", borderWidth: 1, borderColor: "#6EE7B7" },
  successTitle: { color: "#065F46", fontWeight: "700", fontSize: 14 },
  successText: { color: "#047857", fontSize: 12, marginTop: 2 },
  counters: { flexDirection: "row", gap: 8, marginTop: 10 },
  counter: { flex: 1, alignItems: "center", paddingVertical: 10, borderRadius: 11, borderWidth: 1 },
  counterNumber: { fontSize: 18, fontWeight: "700" },
  counterLabel: { fontSize: 9, fontWeight: "600", marginTop: 2 },
  modeCard: { flexDirection: "row", alignItems: "center", gap: 12, padding: 14, marginTop: 12, borderRadius: 14, backgroundColor: colors.surface, borderWidth: 1, borderColor: colors.border },
  modeTitle: { fontSize: 14, fontWeight: "700", color: colors.textPrimary },
  modeText: { fontSize: 12, color: colors.textSecondary, marginTop: 2 },
  dayCard: { backgroundColor: colors.surface, borderWidth: 1, borderColor: colors.border, borderRadius: 14, padding: 12, marginBottom: 8 },
  dayTitle: { fontSize: 14, fontWeight: "700", color: colors.textPrimary, marginBottom: 6 },
  previewRow: { flexDirection: "row", alignItems: "center", gap: 9, paddingVertical: 4 },
  shiftBadge: { width: 92, paddingHorizontal: 7, paddingVertical: 5, borderRadius: 8, borderWidth: 1, alignItems: "center" },
  shiftBadgeText: { fontSize: 11, fontWeight: "700" },
  previewNames: { flex: 1, color: colors.textSecondary, fontSize: 12 },
  importButton: { flexDirection: "row", alignItems: "center", justifyContent: "center", gap: 8, backgroundColor: colors.primary, borderRadius: 14, paddingVertical: 15, marginTop: 18 },
  importButtonText: { color: colors.primaryFg, fontSize: 15, fontWeight: "700" },
  disabled: { opacity: 0.45 },
});
