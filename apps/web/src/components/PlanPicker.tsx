import { Group, Radio, Select, Stack } from "@mantine/core";

import { FAMILIES, REGIONS, type Family } from "../plans";

interface Props {
  plan: Family;
  onPlan: (plan: Family) => void;
  country: string;
  onCountry: (country: string) => void;
  disabled?: boolean;
}

export function PlanPicker({ plan, onPlan, country, onCountry, disabled }: Props) {
  return (
    <Stack gap="md">
      <Radio.Group label="套餐" value={plan} onChange={(value) => {
        if (value === "plus" || value === "team") onPlan(value);
      }}>
        <Group mt="xs">
          {FAMILIES.map(({ id, label }) => (
            <Radio key={id} value={id} label={label} disabled={disabled} />
          ))}
        </Group>
      </Radio.Group>
      <Select
        label={plan === "team" ? "账单国家/地区" : "地区"}
        description={plan === "plus" ? "用于创建结账并对齐出口代理。" : undefined}
        placeholder="请选择"
        searchable
        withAsterisk
        data={REGIONS.map((item) => ({ value: item.code, label: `${item.label} (${item.code})` }))}
        value={country || null}
        onChange={(value) => onCountry(value ?? "")}
        disabled={disabled}
      />
    </Stack>
  );
}
