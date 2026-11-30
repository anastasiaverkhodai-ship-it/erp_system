"""Documented child-care basis; references are reviewed, never auto-approved."""
from datetime import date
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class CareDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reference: str = Field(min_length=1, max_length=500)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    issuer: str = Field(min_length=1, max_length=200)
    issued_on: date


class SickChildCareEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    category: Literal["child_outpatient", "child_inpatient", "child_family",
                      "usual_carer_ill", "child_rehabilitation", "child_sanatorium"]
    medical_case_reference: str = Field(min_length=1, max_length=200)
    child_identity_reference: str = Field(min_length=1, max_length=200)
    child_birth_date: date
    care_start: date
    care_end: date
    medical_certificate: CareDocument
    relationship_document: CareDocument
    disability_document: CareDocument | None = None
    joint_stay_document: CareDocument | None = None
    usual_carer_illness_document: CareDocument | None = None
    rehabilitation_care_document: CareDocument | None = None
    exceptional_family_care_document: CareDocument | None = None
    chornobyl_child_document: CareDocument | None = None
    parent_or_substitute_document: CareDocument | None = None
    chornobyl_care_opinion: CareDocument | None = None

    @property
    def age_at_start(self):
        born, day = self.child_birth_date, self.care_start
        return day.year - born.year - ((day.month, day.day) < (born.month, born.day))

    @property
    def maximum_days(self):
        if self.category == "child_outpatient":
            return None if self.chornobyl_child_document else 14
        if self.category == "child_family":
            return 7 if self.exceptional_family_care_document else 3
        return None

    @model_validator(mode="after")
    def validate_care_basis(self):
        if self.care_start > self.care_end or self.child_birth_date > self.care_start:
            raise ValueError("Invalid child-care dates")
        age = self.age_at_start
        if age >= 18:
            raise ValueError("Child-care basis requires a child under 18")
        if self.category in {"child_outpatient", "child_inpatient"} and age >= 14:
            raise ValueError("This care category requires a child under 14")
        if self.category == "child_family" and age < 14:
            raise ValueError("Under-14 sick children require their dedicated care category")
        if self.category == "child_inpatient" and not self.joint_stay_document:
            raise ValueError("Hospital child care requires documented joint stay")
        if self.category == "usual_carer_ill":
            if not self.usual_carer_illness_document:
                raise ValueError("Usual carer illness requires medical evidence")
            if age >= 3 and not self.disability_document:
                raise ValueError("Care after age three requires documented disability")
        if self.category == "child_rehabilitation":
            if not self.rehabilitation_care_document:
                raise ValueError("Rehabilitation requires a medical opinion on third-party care")
            if age >= 14 and not self.disability_document:
                raise ValueError("Rehabilitation after age fourteen requires documented disability")
        if self.exceptional_family_care_document and self.category != "child_family":
            raise ValueError("Exceptional family-care evidence is inapplicable")
        if self.maximum_days and (self.care_end - self.care_start).days + 1 > self.maximum_days:
            raise ValueError("Care interval exceeds the documented statutory paid-day limit")
        if self.category == "child_sanatorium" and not self.chornobyl_child_document:
            raise ValueError("This sanatorium category requires documented Chornobyl child entitlement")
        if self.chornobyl_child_document:
            if age >= 14 or self.category not in {"child_outpatient", "child_inpatient", "child_sanatorium"}:
                raise ValueError("Chornobyl child entitlement requires care of a sick child under 14")
            if not self.parent_or_substitute_document:
                raise ValueError("Chornobyl child entitlement requires parent or substitute evidence")
            if not self.chornobyl_care_opinion:
                raise ValueError("Chornobyl child entitlement requires a medical care opinion")
        elif self.parent_or_substitute_document or self.chornobyl_care_opinion:
            raise ValueError("Parent entitlement evidence requires the qualifying child document")
        return self
