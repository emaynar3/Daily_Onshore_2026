/*=========================================================
  Parameters – single declaration
=========================================================*/
DECLARE @StartDate DATE = '2026-01-01';
DECLARE @EndDate   DATE = '2026-12-31';

/*=========================================================
  Pre-aggregate: Unique Coders per Day (MRM)
=========================================================*/
;WITH MRM_CodersByDay AS (
    SELECT
        CAST(dss.CODED_ON AS DATE)       AS StatusDate,
        COUNT(DISTINCT dss.CODER_USERID) AS Unique_Coders
    FROM KOSMOS.Ireland.vwDailyStatusSummary dss
    WHERE dss.GCM_BUS_FUNC_STATUS IN ('COMPLETED', 'LOGICAL REJECT', 'REJECTED')
      AND dss.CODED_ON >= @StartDate
      AND dss.CODED_ON <  DATEADD(DAY, 1, @EndDate)
      AND dss.VENDOR_NAME IN (
    'EPISOURCE CV Onshore',
    'IOA Aetna',
    'IOA Anthem',
    'IOA VA',
    'Optum Brentwood',
    'Optum Franklin',
    'Optum XL Onshore',
    'Optum US',
    'Optum US - Tamper',
    'US Remote',
    'US Remote Tamper',
    'AmeriHealth Caritas Family of Companies',
    'iCodify'
)
    GROUP BY CAST(dss.CODED_ON AS DATE)
),

/*=========================================================
  Pre-aggregate: Unique Coders per Day (Episource)
=========================================================*/
EPI_CodersByDay AS (
    SELECT
        CAST(cs.L1FinsihTimestamp AS DATE) AS StatusDate,
        COUNT(DISTINCT cs.L1_OI_ID)          AS Unique_Coders
    FROM KOSMOS.Ireland.vwEpisourceCodingSummary cs
    WHERE cs.Status IN ('3 - L1 Complete','4 - L2 Backlog','9 - Delivered','8 - Ready to Deliver','7 - Master Audit')
      AND cs.CodingLocation = 'Onshore'
      AND cs.ChartType <> 'HEDIS'
      AND cs.CodingScope <> 'HEDIS'
      AND cs.L1User <> 'NLP System User'
      AND cs.L1FinsihTimestamp >= @StartDate
      AND cs.L1FinsihTimestamp <  DATEADD(DAY, 1, @EndDate)
    GROUP BY CAST(cs.L1FinsihTimestamp AS DATE)
),

/*=========================================================
  Eligible Gamma Rules
=========================================================*/
EligibleGammaRules AS (
    SELECT
        GammaRuleId,
        ClientName,
        InformedReview_QA1,
        InformedReview_QA2,
        DVQAQueue,
        WorkItemType
    FROM ClaimRobot.GammaRule
    WHERE InformedReview_QA1 = 1
       OR InformedReview_QA2 = 1
       OR DVQAQueue = 1
       OR WorkItemType = 'RADV Coding'
),

/*=========================================================
  Gamma Base
=========================================================*/
GammaBase AS (
    SELECT
        'Gamma'                         AS Source,
        CAST(p.WorkItemEndDate AS DATE) AS StatusDate,
        'MCARE'                         AS Segment,
        p.ClientName                    AS Client,

        CASE
            WHEN p.Program IN ('CR','CRPL')           THEN 'PHY'
            WHEN p.Program IN ('HCR','HCRPL')         THEN 'HCR'
            WHEN p.Program = 'PAF'                    THEN 'IOA'
            WHEN p.Program = 'HOUSECALLS'             THEN 'Housecalls'
            WHEN p.Program IN ('ACARADV','MARADVRET') THEN 'RADV'
            ELSE 'PHY'
        END AS Review_Type,

        CASE
            WHEN p.Program IN ('CR','CRPL','HCR','HCRPL') THEN 'Chart_Review'
            WHEN p.Program = 'PAF'                        THEN 'IOA'
            WHEN p.Program = 'HOUSECALLS'                 THEN 'Housecalls'
            WHEN p.Program IN ('ACARADV','MARADVRET')     THEN 'RADV'
            ELSE 'Chart_Review'
        END AS Review_Case,

        CASE
            WHEN p.WorkItemType = 'RADV Coding'
                THEN 'FTC'

            WHEN p.ClientName = 'Aetna'
            AND (r.InformedReview_QA1 = 1 OR r.InformedReview_QA2 = 1)
                THEN 'SV'

            WHEN p.ClientName = 'Aetna'
            AND r.DVQAQueue = 1
                THEN 'DVQA'

            WHEN p.ClientName IN ('Anthem','Elevance','WLP')
            AND (r.InformedReview_QA1 = 1 OR r.InformedReview_QA2 = 1)
                THEN 'Informed_Audit'

            ELSE p.WorkItemType
        END AS Coding_Type,

        CAST(NULL AS INT)          AS ISUHC,
        p.ProjectYear              AS Project_Year,
        p.CountWorkItems           AS Chart_Count,
        p.MinutesAuditorWorked     AS Minutes,

        CASE
            WHEN p.CountWorkItems > 0
            THEN CAST(p.CountDXID AS FLOAT) / p.CountWorkItems
            ELSE NULL
        END AS [Avg-Pages],

        p.AuditorUserName
    FROM [Kosmos].[GammaSuite].[GammaSuiteReporting_ProductionByUser] p
    JOIN EligibleGammaRules r
        ON p.GammaRuleId = r.GammaRuleId
    WHERE (
        p.ClientName IN ('Aetna','Elevance','Anthem','WLP')
     OR p.ClientName LIKE '%UHC%'
     OR p.ClientName LIKE '%Medica%'
     OR p.ClientName LIKE '%Tufts%'
      )
  AND p.WorkItemEndDate >= @StartDate
  AND p.WorkItemEndDate <  DATEADD(DAY, 1, @EndDate)
  AND (
        p.AuditorLocation LIKE '%US%'
     OR p.AuditorLocation LIKE '%Onshore%'
     OR p.AuditorLocation LIKE '%On-Shore%' 
  ) 
) ,

/*=========================================================
  Gamma Pre-aggregated (correct grain before UNION)
=========================================================*/
GammaAgg AS (
    SELECT
        Source,
        StatusDate,
        Segment,
        Client,
        Review_Type,
        Review_Case,
        ISUHC,
        Coding_Type,
        Project_Year,
        SUM(Chart_Count)                                        AS Chart_Count,
        SUM(Minutes)                                            AS Minutes,
        CASE
            WHEN SUM(Chart_Count) > 0
            THEN SUM([Avg-Pages] * Chart_Count) / SUM(Chart_Count)
            ELSE NULL
        END                                                     AS [Avg-Pages],
        COUNT(DISTINCT AuditorUserName)                         AS Unique_Coders
    FROM GammaBase
    GROUP BY
        Source,
        StatusDate,
        Segment,
        Client,
        Review_Type,
        Review_Case,
        ISUHC,
        Coding_Type,
        Project_Year
),

/*=========================================================
  UNION ALL — all three sources
  NOTE: Unique_Coders is NULL for MRM and Episource here.
        It is resolved safely in the final SELECT via MAX()
        joined back to the day-level CTEs — preventing the
        fan-out duplication bug.
=========================================================*/
CombinedBase AS (
/*==================== MRM ====================*/
SELECT
    'MRM'                      AS Source,
    CAST(dss.CODED_ON AS DATE) AS StatusDate,
    dss.GCM_BUSINESS_SEGMENT   AS Segment,
    CASE
        WHEN dss.GCM_BUSINESS_SEGMENT = 'MCAID'
        AND dss.ISUHC = 1
            THEN COALESCE(dss.HP_CD, dss.ClientMapping)
        ELSE dss.ClientMapping
        END AS Client,

    /* Review_Type */
    CASE
        WHEN dss.REVIEW_TYPE IN ('CR','RACCR') THEN 'CR'
        WHEN dss.REVIEW_TYPE IN ('HCR') THEN 'HCR'
        WHEN dss.REVIEW_TYPE = 'PAF' THEN 'IOA'
        WHEN dss.REVIEW_TYPE = 'HOUSECALLS' THEN 'Housecalls'
        WHEN dss.REVIEW_TYPE IN (
            'ACARADV',
            'MARADVRET',
            'ACARADVRET',
            'OOARADVRET'
        ) THEN 'RADV'
        WHEN dss.REVIEW_TYPE IN (
            'ACARET',
            'ACAHCRRET',
            'ACARADVRET',
            'MAHCRRET',
            'MARADVRET',
            'MARET',
            'OOACRRET',
            'OOARADVRET'
        ) THEN 'PHY'
        WHEN dss.REVIEW_TYPE = 'STOR' THEN 'STOR'
        ELSE dss.REVIEW_TYPE
    END AS Review_Type,

    /* Review_Case */
    CASE
        WHEN dss.REVIEW_TYPE IN ('CR','CRPL','RACCR')                       THEN 'Chart_Review'
        WHEN dss.REVIEW_TYPE IN ('HCR','HCRPL')                             THEN 'HCR'
        WHEN dss.REVIEW_TYPE = 'PAF'                                        THEN 'IOA'
        WHEN dss.REVIEW_TYPE = 'HOUSECALLS'                                 THEN 'Housecalls'
        WHEN dss.REVIEW_TYPE IN ('ACARADV','MARADVRET','ACARADVRET',
                                  'OOARADVRET')                             THEN 'RADV'
        WHEN dss.REVIEW_TYPE IN ('ACARET','ACAHCRRET','MAHCRRET',
                                  'MARET','OOACRRET')                       THEN 'Chart_Review'
        WHEN dss.REVIEW_TYPE = 'STOR'                                       THEN 'STOR'
        ELSE dss.REVIEW_TYPE
    END AS Review_Case,

    dss.ISUHC AS ISUHC,

    /* Coding_Type with blank/NULL cleanup + GCM_BUSS_FUNC_NAME mapping */
    COALESCE(
        clean.Clean_Coding_Type,
        m.Mapped_Coding_Type,
        'Unmapped'
    ) AS Coding_Type,

    dss.GCM_PROJECT_YEAR AS Project_Year,

    /* 
       Chart_Count now includes:
       - COMPLETED
       - LOGICAL REJECT / REJECTED only when MinutesInChart > 0
    */
    SUM(dss.ChartCount) AS Chart_Count,

    /*
       Minutes now follows the same population as Chart_Count,
       because the WHERE clause already filters to included cases only.
    */
    SUM(dss.MinutesInChart) AS Minutes,

    /*
       Avg pages now follows the same population as Chart_Count.
    */
    CASE
        WHEN SUM(dss.ChartCount) > 0
        THEN SUM(CAST(dss.PagesInChart AS FLOAT)) / SUM(dss.ChartCount)
        ELSE NULL
    END AS [Avg-Pages],

    NULL AS Unique_Coders

FROM KOSMOS.Ireland.vwDailyStatusSummary dss

OUTER APPLY (
    SELECT
        NULLIF(LTRIM(RTRIM(dss.CODING_TYPE)), '') AS Clean_Coding_Type,
        UPPER(NULLIF(LTRIM(RTRIM(dss.GCM_BUSS_FUNC_NAME)), '')) AS Clean_Bus_Func
) clean

LEFT JOIN (
    VALUES
        ('CVQA',   'CV'),
        ('CODING', 'FTC'),
        ('SLR',    'SLR'),
        ('CV',     'CV')
) m(GCM_BUSS_FUNC_NAME, Mapped_Coding_Type)
    ON clean.Clean_Bus_Func = m.GCM_BUSS_FUNC_NAME

WHERE (
        dss.GCM_BUS_FUNC_STATUS = 'COMPLETED'
        OR (
            dss.GCM_BUS_FUNC_STATUS IN ('LOGICAL REJECT', 'REJECTED')
            AND ISNULL(dss.MinutesInChart, 0) > 0
        )
      )
  AND dss.CODED_ON >= @StartDate
  AND dss.CODED_ON <  DATEADD(DAY, 1, @EndDate)
  AND dss.ClientMapping <> 'WELLVANA'
  AND dss.VENDOR_NAME IN (
        'EPISOURCE CV Onshore',
        'IOA Aetna',
        'IOA Anthem',
        'IOA VA',
        'Optum Brentwood',
        'Optum Franklin',
        'Optum XL Onshore',
        'Optum US',
        'Optum US - Tamper',
        'US Remote',
        'US Remote Tamper',
        'AmeriHealth Caritas Family of Companies',
        'iCodify'
    )

GROUP BY
    CAST(dss.CODED_ON AS DATE),
    dss.GCM_BUSINESS_SEGMENT,

    CASE
    WHEN dss.GCM_BUSINESS_SEGMENT = 'MCAID'
     AND dss.ISUHC = 1
        THEN COALESCE(dss.HP_CD, dss.ClientMapping)
    ELSE dss.ClientMapping
END,

    dss.REVIEW_TYPE,
    dss.ISUHC,

    COALESCE(
        clean.Clean_Coding_Type,
        m.Mapped_Coding_Type,
        'Unmapped'
    ),

    dss.GCM_PROJECT_YEAR

    UNION ALL

    /*==================== Episource ====================*/
    SELECT
        'Episource'                              AS Source,
        CAST(cs.L1FinsihTimestamp AS DATE)       AS StatusDate,
        cs.BusinessSegment                       AS Segment,
        cs.ClientName                            AS Client,
        cs.ChartType                             AS Review_Type,
        'Chart_Review'                           AS Review_Case,
        NULL                                     AS ISUHC,
        epi.Coding_Type                          AS Coding_Type,
        cs.ProjectYear                           AS Project_Year,
        SUM(cs.ChartCount)                       AS Chart_Count,
        SUM(cs.L1ActiveSessionTimeSec) / 60.0    AS Minutes,
        CASE
            WHEN SUM(cs.ChartCount) > 0
            THEN SUM(CAST(cs.SumTotalChartPages AS FLOAT)) / SUM(cs.ChartCount)
            ELSE NULL
        END                                      AS [Avg-Pages],
        NULL                                     AS Unique_Coders
    FROM KOSMOS.Ireland.vwEpisourceCodingSummary cs

CROSS APPLY (
    VALUES (
        CASE
            /* Case 1 - WellMed EMR CR eCW */
            WHEN cs.ClientName LIKE '%WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_EMR_CR_eCW',
                    '2026_ONS_EMR_CR_eCW_Prisma',
                    '2026_ONS_EMR_CR_Premier',
                    '2026_ONS_EMR_CR_WFMA',
                    '2026_ONS_EMR_CR_TR',
                    '1LR_dEMR_eCW',
                    '1LR_dEMR_WFMA',
                    'FL_1LR_dEMR_eCW'
                 )
                THEN 'L1 CR EMR- eCW'

            /* Case 2 - WellMed EMR CR */
            WHEN cs.ClientName LIKE '%WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_EMR_CR_THC',
                    '2026_ONS_EMR_CR_Hunt',
                    '2026_ONS_EMR_CR_UTHSCSA',
                    '2026_ONS_EMR_CR_FLMC',
                    '2026_ONS_EMR_CR_Gonzaba',
                    '2026_ONS_EMR_CR_CMA',
                    '2026_ONS_EMR_CR_Privia',
                    '2026_ONS_EMR_CR_Catalyst',
                    '1LR_dEMR_UTHSCSA',
                    '1LR_dEMR_THC',
                    '1LR_dEMR_CMA',
                    '1LR_dEMR_Privia',
                    '1LR_dEMR_Catalyst'
                 )
                THEN 'L1 CR EMR'

            /* Case 3 - WellMed ATT */
            WHEN cs.ClientName LIKE '%WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_ATT_Gonzaba',
                    '2026_ONS_ATT_CMA',
                    '2026_ONS_ATT_THC',
                    '2026_ONS_ATT_Privia',
                    '2026_ONS_ATT_Paper',
                    'ATT-THC',
                    'ATT-CMA',
                    'ATT-Privia'
                 )
                THEN 'L1 ATT'

            /* Case 4 - WellMed BH */
            WHEN cs.ProjectName IN (
                    'WellMed|MA Onshore BH Chart Review 2026|CRP|01260576',
                    'OptumCare WellMed|MA Onshore BH Chart Review 2025|CRP|01250933'
                 )
                THEN 'L1 BH'

            /* Case 5 - WellMed NLP Digital */
            WHEN cs.ClientName LIKE '%WellMed%'
             AND cs.SubQueue = '2026_ONS_1LR_NLP_Digital'
                THEN 'L1 CR NLP- Digital'

            /* Case 6 - WellMed NLP PCP */
            WHEN cs.ClientName LIKE '%WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_1LR_NLP_PCP',
                    '1LR_NLP_PCP',
                    'FL_1LR_NLP_PCP'
                 )
                THEN 'L1 CR NLP- PCP'

            /* Case 7 - WellMed NLP HOS */
            WHEN cs.ClientName LIKE '%WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_1LR_NLP_HOSP',
                    '1LR_NLP_HOSP',
                    'FL_1LR_NLP_HOSP'
                 )
                THEN 'L1 CR NLP- HOS'

            /* Case 8 - WellMed NLP SPC */
            WHEN cs.ClientName LIKE '%WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_1LR_NLP_SPC',
                    '1LR_NLP_SPC',
                    'FL_1LR_NLP_SPC'
                 )
                THEN 'L1 CR NLP- SPC'

            /* Case 9 - WellMed / Optum FL DataQ */
            WHEN cs.ProjectName LIKE '%DataQ%'
                THEN 'DataQ'

            /* Default Episource coding type */
            ELSE ISNULL(cs.CodeCaptureMethodology, 'FTC')
        END
    )
) epi(Coding_Type)

    WHERE cs.Status IN (
            '3 - L1 Complete',
            '4 - L2 Backlog',
            '5 - L2 WIP',
            '6 - L2 Complete',
            '7 - Master Audit',
            '8 - Ready to Deliver',
            '9 - Delivered',
            '10 - Hold'
          )
      AND cs.CodingLocation = 'Onshore'
      AND cs.ChartType <> 'HEDIS'
      AND cs.CodingScope <> 'HEDIS'
      AND cs.L1User <> 'NLP System User'
      AND cs.L1FinsihTimestamp >= @StartDate
      AND cs.L1FinsihTimestamp <  DATEADD(DAY, 1, @EndDate)

    GROUP BY
        CAST(cs.L1FinsihTimestamp AS DATE),
        cs.BusinessSegment,
        cs.ClientName,
        cs.ChartType,
        epi.Coding_Type,
        cs.ProjectYear

    UNION ALL

    /*==================== Gamma ====================*/
    SELECT
        Source,
        StatusDate,
        Segment,
        Client,
        Review_Type,
        Review_Case,
        ISUHC,
        Coding_Type,
        Project_Year,
        Chart_Count,
        Minutes,
        [Avg-Pages],
        Unique_Coders          -- already correct grain from GammaAgg
    FROM GammaAgg
)

/*=========================================================
  FINAL OUTPUT
  - MRM  → Unique_Coders via MAX(mcd.Unique_Coders) per date
  - EPI  → Unique_Coders via MAX(ecd.Unique_Coders) per date
  - Gamma→ Unique_Coders via SUM() since already at correct grain
=========================================================*/
SELECT
    x.Source,
    x.StatusDate,
    x.Segment,
    x.Client,
    x.Review_Type,
    x.Review_Case,
    x.ISUHC,
    x.Coding_Type,
    x.Project_Year,
    SUM(x.Chart_Count)      AS Chart_Count,
    SUM(x.Minutes)          AS Minutes,
    CASE
        WHEN SUM(x.Minutes) > 0
        THEN SUM(x.Chart_Count) / (SUM(x.Minutes) / 60.0)
        ELSE NULL
    END                     AS CPH,
    CASE
        WHEN SUM(x.Chart_Count) > 0
        THEN SUM(x.[Avg-Pages] * x.Chart_Count) / SUM(x.Chart_Count)
        ELSE NULL
    END                     AS [Avg-Pages],

    /*---------------------------------------------------------
      Unique_Coders logic per source:
        MRM/Episource → MAX() from day-level CTE (one value
                         per date, avoids SUM fan-out inflation)
        Gamma         → SUM() already aggregated at correct grain
    ---------------------------------------------------------*/
    CASE
        WHEN x.Source = 'MRM'
            THEN MAX(mcd.Unique_Coders)
        WHEN x.Source = 'Episource'
            THEN MAX(ecd.Unique_Coders)
        WHEN x.Source = 'Gamma'
            THEN SUM(x.Unique_Coders)
        ELSE NULL
    END                     AS Unique_Coders

FROM CombinedBase x

LEFT JOIN MRM_CodersByDay mcd
    ON x.Source     = 'MRM'
   AND x.StatusDate = mcd.StatusDate

LEFT JOIN EPI_CodersByDay ecd
    ON x.Source     = 'Episource'
   AND x.StatusDate = ecd.StatusDate

GROUP BY
    x.Source,
    x.StatusDate,
    x.Segment,
    x.Client,
    x.Review_Type,
    x.Review_Case,
    x.ISUHC,
    x.Coding_Type,
    x.Project_Year

ORDER BY
    x.StatusDate,
    x.Source,
    x.Client;