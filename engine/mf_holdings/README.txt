Optional. If the engine cannot find a fund's holdings, put the fund's monthly
portfolio here as a CSV named after its AMFI code, for example 135781.csv:

name,weight,sector
HDFC Bank Ltd,9.8,Banks
ICICI Bank Ltd,7.1,Banks
Infosys Ltd,5.2,IT - Software

weight = % of the fund's net assets (from the AMC's monthly portfolio factsheet).
The engine uses this file instead of searching the web for that fund.
