<template>
  <div class="app-shell">
    <aside class="app-side">
      <h1 class="app-title">重大动物疫病防控系统</h1>
      <nav class="nav-list">
        <RouterLink v-for="item in navItems" :key="item.path" :to="item.path" class="nav-item">
          {{ item.label }}
        </RouterLink>
      </nav>
    </aside>
    <main class="app-main">
      <header class="app-head">
        <span class="head-desc">防疫员、检疫员和兽医主管共同管理养殖场免疫接种和疫情排查，记录抗体检测结果和扑杀处置，核验免疫密度后按防控方案启动应急响应。</span>
      </header>
      <RouterView :key="$route.path" />
    </main>
  </div>
</template>

<script setup lang="ts">
const navItems = [{ label: "运营概览", path: "/" }, { label: "防控仪表板", path: "/dashboard" }, { label: "养殖场登记", path: "/farm_register" }, { label: "疫苗管理", path: "/vaccine_manage" }, { label: "免疫记录", path: "/immunity_record" }, { label: "抗体检测", path: "/antibody_test" }, { label: "疫情报告", path: "/outbreak_report" }, { label: "扑杀处置", path: "/cull_disposal" }, { label: "疫区划定", path: "/epidemic_zone" }, { label: "检疫监督", path: "/quarantine_check" }, { label: "消毒灭源", path: "/disinfect_work" }, { label: "防护服配单", path: "/ppe-allocations" }, { label: "流行病学调查", path: "/monitor_survey" }, { label: "应急物资", path: "/emergency_supply" }, { label: "人员培训", path: "/personnel_train" }, { label: "实验室认证", path: "/lab_accredit" }, { label: "信息报送", path: "/data_reporting" }, { label: "跨境联防", path: "/cross_border" }, { label: "扑杀补偿", path: "/compensation_fund" }, { label: "风险评估", path: "/risk_assessment" }, { label: "年度总结", path: "/annual_summary" }]
</script>
