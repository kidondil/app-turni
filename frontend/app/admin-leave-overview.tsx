import React, { useCallback, useMemo, useState } from "react";
import { ActivityIndicator, PanResponder, ScrollView, StyleSheet, Text, TouchableOpacity, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { useFocusEffect, useRouter } from "expo-router";
import { Ionicons } from "@expo/vector-icons";
import { apiErrorMessage, apiRequest } from "@/src/api";
import { useUser } from "@/src/context/UserContext";
import { colors, monthNamesIt } from "@/src/theme";
import { formatIsoDateIt, isoDateFromParts } from "@/src/utils/dates";

const groups = [
  { role: "Autista", label: "Autisti" },
  { role: "Capoturno", label: "Capoturno" },
  { role: "Soccorritore", label: "Soccorritori" },
];

type Member = {
  id: string;
  name: string;
  role: string;
  periods: { start_date: string; end_date: string }[];
};

export default function AdminLeaveOverview() {
  const { currentUser } = useUser();
  const router = useRouter();
  const adminId = currentUser?.is_admin ? currentUser.id : undefined;
  const [month, setMonth] = useState(() => {
    const now = new Date();
    return new Date(now.getFullYear(), now.getMonth() + 1, 1);
  });
  const [group, setGroup] = useState(0);
  const [retry, setRetry] = useState(0);
  const [result, setResult] = useState<{ key: string; rows?: Member[]; error?: string }>();
  const monthKey = isoDateFromParts(month.getFullYear(), month.getMonth(), 1).slice(0, 7);
  const key = `${adminId}/${monthKey}/${retry}`;
  useFocusEffect(useCallback(() => {
    if (!adminId) return;
    let active = true;
    apiRequest<Member[]>(`/api/leave-overview?month=${monthKey}`).then(
      (rows) => { if (active) setResult({ key, rows }); },
      (error) => { if (active) setResult({ key, error: apiErrorMessage(error, "Non riesco a caricare le ferie") }); },
    );
    return () => { active = false; };
  }, [adminId, key, monthKey]));
  const swipe = useMemo(() => PanResponder.create({
    onMoveShouldSetPanResponderCapture: (_, g) => g.numberActiveTouches === 1
      && Math.abs(g.dx) > 18 && Math.abs(g.dx) > Math.abs(g.dy) * 1.5,
    onPanResponderRelease: (_, g) => {
      if (Math.abs(g.dx) >= 50 && Math.abs(g.dx) > Math.abs(g.dy) * 1.5) {
        setGroup((index) => (index + (g.dx < 0 ? 1 : -1) + groups.length) % groups.length);
      }
    },
  }), []);
  const move = (delta: number) => setMonth((date) => new Date(date.getFullYear(), date.getMonth() + delta, 1));
  const data = result?.key === key ? result : undefined;
  const rows = data?.rows?.filter((member) => member.role === groups[group].role);

  return (
    <SafeAreaView style={styles.screen} edges={["top"]}>
      <View style={styles.bar}>
        <TouchableOpacity style={styles.button} onPress={() => router.back()} accessibilityLabel="Indietro">
          <Ionicons name="chevron-back" size={24} color={colors.textPrimary} />
        </TouchableOpacity>
        <Text style={styles.title}>Verifica ferie</Text>
        <View style={styles.button} />
      </View>
      {!adminId ? <Text style={styles.note}>Riservato agli amministratori.</Text> : (
        <View style={styles.content}>
          <View style={styles.bar}>
            <TouchableOpacity style={styles.button} onPress={() => move(-1)} accessibilityLabel="Mese precedente">
              <Ionicons name="chevron-back" size={22} color={colors.textPrimary} />
            </TouchableOpacity>
            <Text style={styles.month}>{monthNamesIt[month.getMonth()]} {month.getFullYear()}</Text>
            <TouchableOpacity style={styles.button} onPress={() => move(1)} accessibilityLabel="Mese successivo">
              <Ionicons name="chevron-forward" size={22} color={colors.textPrimary} />
            </TouchableOpacity>
          </View>
          <View style={styles.tabs}>
            {groups.map(({ role, label }, index) => (
              <TouchableOpacity key={role} style={[styles.tab, group === index && styles.active]}
                accessibilityRole="tab" accessibilityState={{ selected: group === index }} onPress={() => setGroup(index)}>
                <Text style={[styles.tabText, group === index && styles.activeText]}>{label}</Text>
              </TouchableOpacity>
            ))}
          </View>
          <Text style={styles.note}>Ferie approvate e importate · Scorri di lato per cambiare gruppo</Text>
          <View style={{ flex: 1 }} {...swipe.panHandlers}>
            <ScrollView contentContainerStyle={styles.list}>
              {!data ? <ActivityIndicator size="large" color={colors.primary} /> : data.error ? (
                <TouchableOpacity style={styles.card} onPress={() => setRetry((value) => value + 1)}>
                  <Text style={styles.name}>{data.error}</Text>
                  <Text style={styles.dates}>Tocca per riprovare</Text>
                </TouchableOpacity>
              ) : !rows?.length ? <Text style={styles.note}>Nessuna ferie registrata per questo gruppo nel mese.</Text>
                : rows.map((member) => (
                  <View key={member.id} style={styles.card}>
                    <Text style={styles.name}>{member.name}</Text>
                    {member.periods.map(({ start_date, end_date }) => (
                      <Text key={start_date} style={styles.dates}>
                        {formatIsoDateIt(start_date)}{start_date !== end_date && ` → ${formatIsoDateIt(end_date)}`}
                      </Text>
                    ))}
                  </View>
                ))}
            </ScrollView>
          </View>
        </View>
      )}
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  content: { flex: 1, paddingHorizontal: 16 },
  bar: { flexDirection: "row", justifyContent: "space-between", alignItems: "center", paddingVertical: 6 },
  button: { width: 44, height: 44, alignItems: "center", justifyContent: "center" },
  title: { fontSize: 18, fontWeight: "700", color: colors.textPrimary },
  month: { fontSize: 18, fontWeight: "700", textTransform: "capitalize", color: colors.textPrimary },
  tabs: { flexDirection: "row", gap: 6 },
  tab: { flex: 1, paddingVertical: 12, alignItems: "center", backgroundColor: colors.surface, borderRadius: 10 },
  active: { backgroundColor: colors.primary },
  tabText: { fontSize: 13, fontWeight: "700", color: colors.textPrimary },
  activeText: { color: colors.primaryFg },
  note: { color: colors.textSecondary, marginVertical: 12, textAlign: "center" },
  list: { flexGrow: 1, gap: 10, paddingBottom: 24 },
  card: { padding: 14, borderRadius: 12, borderWidth: 1, borderColor: colors.border, backgroundColor: colors.surface },
  name: { fontSize: 15, fontWeight: "700", color: colors.textPrimary },
  dates: { marginTop: 6, color: colors.textSecondary },
});
