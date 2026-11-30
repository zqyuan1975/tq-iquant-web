<script setup lang="ts">
import { useRoute } from 'vue-router'
import PageHeader from '../components/PageHeader.vue'

const route = useRoute()
</script>

<template>
  <PageHeader title="页面不存在" />
  <div class="card" style="padding:16px">
    <p style="margin:0 0 8px">没有找到路径 <code>{{ route.fullPath }}</code> 对应的页面。</p>
    <p style="margin:0 0 12px" class="form-hint">
      可能是书签过期或链接写错；左侧菜单可回到任意功能页。
    </p>
    <router-link class="btn btn-sm" to="/dashboard">返回状态总览</router-link>
  </div>
</template>
