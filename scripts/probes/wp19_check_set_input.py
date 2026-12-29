import json
from policyengine_us import CountryTaxBenefitSystem, Simulation
system=CountryTaxBenefitSystem()
base={
 'people': {'p1': {'ssi': {'2025-06': 0}, 'receives_ssi': {'2025-06': False}}},
 'households': {'h1': {'members':['p1'], 'state_code': {'2025-06': 'CA'}}},
 'tax_units': {'tu1': {'members':['p1']}},
 'families': {'f1': {'members':['p1']}},
 'spm_units': {'su1': {'members':['p1']}},
 'marital_units': {'mu1': {'members':['p1']}},
}
for mode in ['declared_input','set_input_after_init','no_indicator']:
 s=json.loads(json.dumps(base))
 if mode=='declared_input':
  s['people']['p1']['medicaid_ltss_has_section_1619b_ssi_status']={'2025-06': True}
 sim=Simulation(tax_benefit_system=system, situation=s)
 if mode=='set_input_after_init':
  sim.set_input('medicaid_ltss_has_section_1619b_ssi_status','2025-06',[True])
 out={
  'indicator_month': sim.calculate('medicaid_ltss_has_section_1619b_ssi_status','2025-06').tolist(),
  'indicator_year': sim.calculate('medicaid_ltss_has_section_1619b_ssi_status','2025').tolist(),
  'recipient_year': sim.calculate('is_ssi_recipient_for_medicaid','2025').tolist(),
 }
 print(mode,json.dumps(out))
