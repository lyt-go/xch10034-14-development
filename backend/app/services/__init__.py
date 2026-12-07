"""领域服务注册表：通用资源路由按模块 key 分派到独立业务服务。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.farm_register import FarmRegisterService
from app.services.vaccine_manage import VaccineManageService
from app.services.immunity_record import ImmunityRecordService
from app.services.antibody_test import AntibodyTestService
from app.services.outbreak_report import OutbreakReportService
from app.services.cull_disposal import CullDisposalService
from app.services.epidemic_zone import EpidemicZoneService
from app.services.quarantine_check import QuarantineCheckService
from app.services.disinfect_work import DisinfectWorkService
from app.services.ppe_allocation import PpeAllocationService
from app.services.monitor_survey import MonitorSurveyService
from app.services.emergency_supply import EmergencySupplyService
from app.services.personnel_train import PersonnelTrainService
from app.services.lab_accredit import LabAccreditService
from app.services.data_reporting import DataReportingService
from app.services.cross_border import CrossBorderService
from app.services.compensation_fund import CompensationFundService
from app.services.risk_assessment import RiskAssessmentService
from app.services.annual_summary import AnnualSummaryService

SERVICES: dict[str, BaseModuleService] = {
    "farm_register": FarmRegisterService(),
    "vaccine_manage": VaccineManageService(),
    "immunity_record": ImmunityRecordService(),
    "antibody_test": AntibodyTestService(),
    "outbreak_report": OutbreakReportService(),
    "cull_disposal": CullDisposalService(),
    "epidemic_zone": EpidemicZoneService(),
    "quarantine_check": QuarantineCheckService(),
    "disinfect_work": DisinfectWorkService(),
    "ppe_allocation": PpeAllocationService(),
    "monitor_survey": MonitorSurveyService(),
    "emergency_supply": EmergencySupplyService(),
    "personnel_train": PersonnelTrainService(),
    "lab_accredit": LabAccreditService(),
    "data_reporting": DataReportingService(),
    "cross_border": CrossBorderService(),
    "compensation_fund": CompensationFundService(),
    "risk_assessment": RiskAssessmentService(),
    "annual_summary": AnnualSummaryService(),
}


def service_for(module: str) -> BaseModuleService | None:
    return SERVICES.get(module)
